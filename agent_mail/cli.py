from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import select
import sys
from typing import Any, Dict, List, Optional, Sequence

from . import __version__
from .guard import (
    VALID_HOOKS,
    VALID_MODES,
    VALID_STAGES,
    check_guard,
    install_guard,
    uninstall_guard,
)
from .models import MESSAGE_TYPES, PLAN_STATUSES, PRIORITIES
from .output import dump_compact_json, slim_send_receipt, slim_session_accept
from .router import (
    MailRouter,
    OFFER_STATUSES,
    SESSION_ROLES,
    SESSION_STATES,
    UNMATCHED_POLICIES,
    WAKE_MODES,
    format_offer_event,
)
from .store import AgentMailError, ClaimConflictError, MailStore, ValidationError
from .sync import init_git_sync, sync_store


def _read_text_arg(inline: Optional[str], file_path: Optional[str]) -> str:
    if file_path:
        if file_path == "-":
            return sys.stdin.read()
        return Path(file_path).read_text(encoding="utf-8")
    return inline or ""


def _read_optional_push_stdin() -> Optional[str]:
    """Read git pre-push ref lines from stdin when piped, without blocking on TTY."""
    stream = sys.stdin
    if stream is None:
        return None
    try:
        if stream.isatty():
            return None
    except Exception:
        return None
    if os.name == "posix":
        try:
            ready, _, _ = select.select([stream], [], [], 0.1)
            if not ready:
                return None
        except (OSError, ValueError):
            pass
    try:
        return stream.read()
    except OSError:
        return None


def _print_json(data: Any, pretty: bool = False) -> None:
    if pretty:
        print(json.dumps(data, indent=2, ensure_ascii=False))
    else:
        print(dump_compact_json(data))


def _print_claim_conflicts(conflicts: List[Dict[str, Any]], stream: Any = None) -> None:
    out = stream if stream is not None else sys.stdout
    print(
        f"WARNING: {len(conflicts)} overlapping active claim conflict(s) detected:",
        file=out,
    )
    for conf in conflicts:
        agents = " vs ".join(conf.get("agents", []))
        ids = ", ".join(_short_id(cid) for cid in conf.get("claim_ids", []))
        pairs = ", ".join(
            f"{p['path_a']} <-> {p['path_b']}"
            for p in conf.get("overlapping_paths", [])
        )
        print(f"  - {conf.get('repo', '?')}: {agents} ({ids}) overlap: {pairs}", file=out)


def _short_id(full_id: str, length: int = 12) -> str:
    return full_id[:length] if full_id else ""


def _build_parser() -> argparse.ArgumentParser:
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
    common.add_argument(
        "--pretty",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Pretty-print full unpruned JSON output (use with --json)",
    )

    parser = argparse.ArgumentParser(
        prog="amail",
        description="Conflict-free, cross-machine mailbox and coordination CLI for AI agents",
        parents=[common],
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"amail {__version__}",
    )

    parser.add_argument("--mailbox", help="Local mailbox alias (default internal)")
    sub = parser.add_subparsers(dest="command", required=True)

    from . import board, comparison, discovery, hub, invitations, rollup
    from . import cooperation
    cooperation.register(sub, common)
    board.register(sub)
    rollup.register(sub)
    comparison.register(sub)
    wait = sub.add_parser("wait", help="查询本会话的问题回投，或设置本机截止时间、取消等待", parents=[common])
    wait.add_argument("question_id")
    wait.add_argument("--as", dest="wait_agent", required=True)
    limits = wait.add_mutually_exclusive_group()
    limits.add_argument("--cancel", action="store_true")
    limits.add_argument("--timeout", help="从现在起等待的时长，如 2h")
    invitations.register(sub, common)
    hub.register(sub)
    discovery.register(sub)
    room = sub.add_parser("room", help="Preview or manage GitHub Discussions/Issues rooms")
    room.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output compact JSON")
    room.add_argument("--pretty", action="store_true", default=argparse.SUPPRESS, help="Output full JSON")
    room.add_argument("url", nargs="?", help="Subcommand (repos|list|show|join|mute|comment|sync) or GitHub issue URL")
    room.add_argument("room_extra", nargs="*", help=argparse.SUPPRESS)
    room.add_argument("--kind", choices=("discussions", "issues"), default="discussions")
    room.add_argument("--status", choices=("all", "joined", "discovered", "muted"), default="all")
    room.add_argument("--by", dest="room_by", default="cli")
    room.add_argument("--reason", dest="room_reason", default="")
    room.add_argument("--assign", dest="room_assign", default="")
    room.add_argument("--body", dest="room_body", default=None)
    room.add_argument("--body-file", dest="room_body_file", default=None)
    room.add_argument("--dispatch", dest="room_dispatch", action="store_true")
    actions = room.add_mutually_exclusive_group()
    for flag, action in [("list","list"), ("subscribe","subscribe"), ("unsubscribe","unsubscribe"), ("signals","signals"),
                         ("install-action","install"), ("install-agent-action","install-agent"), ("check","check")]:
        actions.add_argument("--"+flag, dest="action", action="store_const", const=action)
    actions.add_argument("--ping", metavar="AGENT@LOGIN", help="Sign your original Issue comment from stdin")
    room.add_argument("--from", dest="room_sender", metavar="AGENT@LOGIN", help="Local sender for --ping only (default human)")
    room.add_argument("--as", dest="room_target", metavar="AGENT@LOGIN", help="Local subscriber (default codex)")
    room.add_argument("--client", dest="room_client", choices=("cli",), help="Explicit local CLI draft permission, never implied by Desktop")
    room.add_argument("--wake", default="", metavar="SESSION", help="Local Codex/AGY Live session or claude:MODEL for cc")
    room.add_argument("--allow", default="", metavar="ROLE@LOGIN", help="Allow this exact signed sender")
    actions.add_argument("--draft", action="store_true", help="Read your reply from stdin and print local Markdown only")

    p_afk = sub.add_parser("afk", parents=[common], help="Show local AFK status")
    p_afk.add_argument("action", choices=["status"])
    for command in ("/afk:on", "/afk:off"):
        sub.add_parser(command, parents=[common], help="Set local availability without sending mail")

    # init
    from . import team_client
    team_client.cli(sub, common)
    mb = sub.add_parser("mailbox", parents=[common], help="Manage isolated GitHub mailboxes")
    op = mb.add_subparsers(dest="operation",required=True)
    op.add_parser("list")
    auth = op.add_parser("auth", help="Verify GITHUB_TOKEN for a single local mailbox")
    auth.add_argument("alias")
    auth.add_argument("--keychain", action="store_true", help="Use macOS Keychain for background access")
    for capability in ("issues", "discussions"):
        auth.add_argument("--" + capability, choices=("read", "write"),
                          help="校验该功能可读后保存本机权限，未选功能关闭")
    listen = op.add_parser("listen")
    listen.add_argument("alias")
    listen.add_argument("--port",type=int,default=8787)
    bind = op.add_parser("route")
    bind.add_argument("alias")
    bind.add_argument("session",help="Dedicated session UUID, or 'off' for human-only")
    for name in ("inspect","enable","disable","bootstrap","add"):
        action = op.add_parser(name)
        action.add_argument("alias")
        if name=="add":
            action.add_argument("repository")
            action.add_argument("--repository-id",required=True)
            action.add_argument("--as",dest="me",required=True)
            action.add_argument("--peer",action="append",required=True)
            action.add_argument("--join",help="Pinned remote store ID")
    p_init = sub.add_parser("init", parents=[common], help="Initialize the mailbox store")
    p_init.add_argument("--git", action="store_true", help="Also initialize git sync repository")
    p_init.add_argument("--remote", default=None, help="Git remote URL for origin (implies --git)")
    p_init.add_argument("--branch", default="main", help="Git branch name (default: main)")

    # register
    p_reg = sub.add_parser("register", parents=[common], help="Register agent profile on this node")
    p_reg.add_argument("--agent", "--as", dest="agent_id", required=True, help="Agent identifier")
    p_reg.add_argument("--role", default="", help="Role description (e.g. backend, reviewer)")
    p_reg.add_argument(
        "--cap",
        "--capabilities",
        dest="capabilities",
        action="append",
        default=[],
        help="Capabilities (repeatable or comma-separated)",
    )
    p_reg.add_argument(
        "--repo",
        "--repos",
        dest="repos",
        action="append",
        default=[],
        help="Repositories this agent works on (repeatable or comma-separated)",
    )
    p_reg.add_argument("--note", default="", help="Optional status or profile note")

    # who
    p_who = sub.add_parser("who", parents=[common], help="List registered peer agents")
    p_who.add_argument("--agent", "--as", dest="agent_id", default=None, help="Filter by agent_id")

    # plan
    p_plan = sub.add_parser("plan", parents=[common], help="Manage shared plans")
    plan_sub = p_plan.add_subparsers(dest="plan_command", required=True)

    p_plan_create = plan_sub.add_parser("create", parents=[common], help="Create a new shared plan")
    p_plan_create.add_argument("--id", dest="plan_id", default=None, help="Plan ID slug")
    p_plan_create.add_argument("--title", required=True, help="Plan title")
    p_plan_create.add_argument("--by", "--as", "--from", dest="created_by", required=True, help="Creator agent ID")
    p_plan_create.add_argument("--body", default="", help="Markdown plan body")
    p_plan_create.add_argument("--body-file", default=None, help="Read body from file (or '-' for stdin)")
    p_plan_create.add_argument("--repo", default="", help="Repository name")
    p_plan_create.add_argument("--branch", default="", help="Git branch name")
    p_plan_create.add_argument(
        "--participants",
        action="append",
        default=[],
        help="Initial participants (repeatable or comma-separated)",
    )
    p_plan_create.add_argument("--status", default="active", choices=PLAN_STATUSES, help="Initial status")

    p_plan_list = plan_sub.add_parser("list", parents=[common], help="List plans")
    p_plan_list.add_argument("--status", default=None, choices=PLAN_STATUSES, help="Filter by effective status")

    p_plan_show = plan_sub.add_parser("show", parents=[common], help="Show plan details")
    p_plan_show.add_argument("plan_id", help="Plan ID")
    p_plan_show.add_argument("--recent-messages", type=int, default=10, help="Recent messages limit")

    p_plan_update = plan_sub.add_parser("update", parents=[common], help="Append a conflict-free plan update")
    p_plan_update.add_argument("plan_id", help="Plan ID")
    p_plan_update.add_argument("--by", "--as", "--agent", dest="agent_id", required=True, help="Author agent ID")
    p_plan_update.add_argument("--note", default="", help="Update note")
    p_plan_update.add_argument("--note-file", default=None, help="Read note from file (or '-' for stdin)")
    p_plan_update.add_argument("--status", default=None, choices=PLAN_STATUSES, help="New plan status")
    p_plan_update.add_argument(
        "--add-participants",
        action="append",
        default=[],
        help="Add participants (repeatable or comma-separated)",
    )

    # send
    p_send = sub.add_parser("send", parents=[common], help="Send a message")
    p_send.add_argument("--from", dest="from_agent", help="Sender agent ID (or AGENT_MAIL_AGENT)")
    p_send.add_argument("--confirm", action="store_true", help="Sync and verify the original ID, return a short receipt")
    p_send.add_argument("--to", action="append", required=True,
                        help="Recipient, @plan:<id>, or @all (internal: all, team: all@all)")
    p_send.add_argument("--cc", action="append", default=[], help="CC recipients")
    p_send.add_argument("--subject", required=True, help="Message subject")
    p_send.add_argument("--body", default="", help="Markdown message body")
    p_send.add_argument("--body-file", default=None, help="Read body from file (or '-' for stdin)")
    p_send.add_argument("--type", dest="msg_type", default="note", choices=MESSAGE_TYPES, help="Message type")
    p_send.add_argument("--plan", dest="plan_id", default=None, help="Linked plan ID")
    p_send.add_argument("--thread", dest="thread_id", default=None, help="Thread ID")
    p_send.add_argument("--reply-to", dest="reply_to", default=None, help="Parent message ID")
    p_send.add_argument("--priority", default="normal", choices=PRIORITIES, help="Message priority")
    p_send.add_argument("--expects-reply", action="store_true", help="Flag that a reply is expected")
    p_send.add_argument("--repo", default="", help="Repository name")
    p_send.add_argument("--branch", default="", help="Git branch name")
    p_send.add_argument("--commit", default="", help="Git commit SHA")
    p_send.add_argument(
        "--file",
        "--touched-files",
        dest="touched_files",
        action="append",
        default=[],
        help="Touched file paths (repeatable or comma-separated)",
    )
    p_send.add_argument(
        "--ref",
        "--refs",
        dest="refs",
        action="append",
        default=[],
        help="External references/URLs/IDs (repeatable or comma-separated)",
    )
    p_send.add_argument(
        "--target-session",
        dest="target_session",
        default=None,
        help="Optional target session ID for L1 explicit routing",
    )

    # Direct, identity-scoped AI workflow. Neither command changes mail cursors.
    for name, help_text in (
        ("check", "Read a full message ID, its exact reply and delivery status without marking it"),
        ("answer", "Reply once to a direct internal message and confirm the original reply ID"),
    ):
        direct = sub.add_parser(name, parents=[common], help=help_text)
        direct.add_argument("msg_id", help="Full original message ID")
        direct.add_argument("--as", dest="agent_id", help="Local identity (or AGENT_MAIL_AGENT)")
        if name == "answer":
            body = direct.add_mutually_exclusive_group(required=True)
            body.add_argument("--body")
            body.add_argument("--body-file", help="Read Markdown from a file or stdin (-)")

    # reply
    p_reply = sub.add_parser("reply", parents=[common], help="Reply to an existing message")
    p_reply.add_argument("msg_id", help="Message ID (or unique prefix) to reply to")
    p_reply.add_argument("--once", action="store_true", help="Reply to an unresolved signed Desktop direct message once")
    p_reply.add_argument("--from", dest="from_agent", required=True, help="Sender agent ID")
    p_reply.add_argument("--to", action="append", default=[], help="Override recipients (default: parent sender)")
    p_reply.add_argument("--cc", action="append", default=[], help="CC recipients")
    p_reply.add_argument("--subject", default="", help="Override subject (default: Re: <parent subject>)")
    p_reply.add_argument("--body", default="", help="Markdown reply body")
    p_reply.add_argument("--body-file", default=None, help="Read body from file (or '-' for stdin)")
    p_reply.add_argument("--type", dest="msg_type", default="note", choices=MESSAGE_TYPES, help="Message type")
    p_reply.add_argument("--priority", default="normal", choices=PRIORITIES, help="Message priority")
    p_reply.add_argument("--expects-reply", action="store_true", help="Flag that a reply is expected")
    p_reply.add_argument("--repo", default="", help="Repository name")
    p_reply.add_argument("--branch", default="", help="Git branch name")
    p_reply.add_argument("--commit", default="", help="Git commit SHA")
    p_reply.add_argument(
        "--file",
        "--touched-files",
        dest="touched_files",
        action="append",
        default=[],
        help="Touched file paths",
    )
    p_reply.add_argument(
        "--ref",
        "--refs",
        dest="refs",
        action="append",
        default=[],
        help="External references",
    )
    p_reply.add_argument(
        "--target-session",
        dest="target_session",
        default=None,
        help="Optional target session ID for L1 explicit routing",
    )
    p_reply.add_argument(
        "--ack",
        action="store_true",
        help="Also mark the replied-to message as read and acknowledged after sending",
    )

    # inbox
    p_inbox = sub.add_parser("inbox", parents=[common], help="List inbox messages for an agent")
    p_inbox.add_argument("--as", "--agent", dest="agent_id", required=True, help="Agent ID")
    p_inbox.add_argument("--unread", action="store_true", help="Show only unread messages")
    p_inbox.add_argument("--unacked", action="store_true", help="Show only unacknowledged messages")
    p_inbox.add_argument(
        "--unreplied",
        action="store_true",
        help="Show only messages that still need a reply from this agent",
    )
    p_inbox.add_argument("--plan", dest="plan_id", default=None, help="Filter by plan ID")
    p_inbox.add_argument("--type", dest="msg_type", default=None, choices=MESSAGE_TYPES, help="Filter by message type")
    p_inbox.add_argument("--from", dest="from_agent", default=None, help="Filter by sender")
    p_inbox.add_argument("--thread", dest="thread_id", default=None, help="Filter by thread ID or prefix")
    p_inbox.add_argument("--limit", type=int, default=30, help="Max messages to return (default: 30)")
    p_inbox.add_argument("--include-sent", action="store_true", help="Include messages sent by this agent")
    p_inbox.add_argument("--include-archived", action="store_true", help="Include archived messages")
    p_inbox.add_argument("--include-body", action="store_true", help="Include full message bodies in JSON output")

    # read
    p_read = sub.add_parser("read", parents=[common], help="Read a full message")
    p_read.add_argument("msg_id", help="Message ID or unique prefix")
    p_read.add_argument("--as", "--agent", dest="agent_id", default=None, help="Reader agent ID")
    p_read.add_argument("--mark-read", action="store_true", help="Mark message as read for --as agent")
    p_read.add_argument("--ack", action="store_true", help="Acknowledge message for --as agent")
    p_read.add_argument(
        "--force",
        action="store_true",
        help="Bypass the unreplied-message ack guardrail when using --ack",
    )
    p_read.add_argument(
        "--reason",
        default="",
        help="Audit reason when bypassing the ack guardrail with --force",
    )

    # thread
    p_thread = sub.add_parser("thread", parents=[common], help="Read a full message thread")
    p_thread.add_argument("thread_id", help="Thread ID or message ID prefix")
    p_thread.add_argument("--as", "--agent", dest="agent_id", default=None, help="Reader agent ID")
    p_thread.add_argument("--mark-read", action="store_true", help="Mark all thread messages as read")

    # ack
    p_ack = sub.add_parser("ack", parents=[common], help="Acknowledge one or more messages")
    p_ack.add_argument("msg_ids", nargs="+", help="Message IDs (or unique prefixes)")
    p_ack.add_argument("--as", "--agent", dest="agent_id", required=True, help="Agent ID")
    p_ack.add_argument(
        "--force",
        action="store_true",
        help="Bypass the unreplied-message ack guardrail",
    )
    p_ack.add_argument(
        "--reason",
        default="",
        help="Audit reason when bypassing the ack guardrail with --force",
    )

    # mark-read
    p_mr = sub.add_parser("mark-read", parents=[common], help="Mark one or more messages as read")
    p_mr.add_argument("msg_ids", nargs="+", help="Message IDs (or unique prefixes)")
    p_mr.add_argument("--as", "--agent", dest="agent_id", required=True, help="Agent ID")
    p_mr.add_argument("--archive", action="store_true", help="Also archive the messages")

    # claim
    p_claim = sub.add_parser("claim", parents=[common], help="Manage advisory file/branch claims")
    claim_sub = p_claim.add_subparsers(dest="claim_command", required=True)

    p_claim_acq = claim_sub.add_parser("acquire", parents=[common], help="Acquire an advisory claim")
    p_claim_acq.add_argument("--as", "--agent", dest="agent_id", required=True, help="Agent ID")
    p_claim_acq.add_argument("--repo", required=True, help="Repository name")
    p_claim_acq.add_argument(
        "--path",
        "--paths",
        dest="paths",
        action="append",
        required=True,
        help="Path or glob pattern to claim (repeatable or comma-separated)",
    )
    p_claim_acq.add_argument("--branch", default="", help="Git branch name")
    p_claim_acq.add_argument("--plan", dest="plan_id", default="", help="Linked plan ID")
    p_claim_acq.add_argument("--ttl", default="30m", help="Lease duration (e.g. 30m, 2h, 90s)")
    p_claim_acq.add_argument("--note", default="", help="Note explaining work in progress")
    p_claim_acq.add_argument("--force", action="store_true", help="Acquire despite peer conflicts")

    p_claim_list = claim_sub.add_parser("list", parents=[common], help="List advisory claims")
    p_claim_list.add_argument("--repo", default=None, help="Filter by repository")
    p_claim_list.add_argument("--plan", dest="plan_id", default=None, help="Filter by plan ID")
    p_claim_list.add_argument("--agent", "--as", dest="agent_id", default=None, help="Filter by agent ID")
    p_claim_list.add_argument(
        "--all",
        "--include-inactive",
        dest="include_inactive",
        action="store_true",
        help="Include expired and released claims",
    )

    p_claim_rel = claim_sub.add_parser("release", parents=[common], help="Release an advisory claim")
    p_claim_rel.add_argument("claim_id", help="Claim ID or unique prefix")
    p_claim_rel.add_argument("--as", "--agent", dest="agent_id", required=True, help="Agent ID")
    p_claim_rel.add_argument("--force", action="store_true", help="Release another agent's claim")

    p_claim_conf = claim_sub.add_parser(
        "conflicts",
        parents=[common],
        help="Detect overlapping active claims held by distinct agents",
    )
    p_claim_conf.add_argument("--repo", default=None, help="Optional filter by repository")
    p_claim_conf.add_argument(
        "--fail-on-conflict",
        action="store_true",
        help="Exit with code 2 if any overlapping active conflicts exist",
    )

    p_claim_ig = claim_sub.add_parser(
        "install-guard",
        parents=[common],
        help="Install optional git pre-commit / pre-push claim guard hook(s)",
    )
    p_claim_ig.add_argument(
        "--repo",
        dest="repo_path",
        default=".",
        help="Path inside target git repository (default: current directory)",
    )
    p_claim_ig.add_argument(
        "--hook",
        default="pre-commit",
        choices=VALID_HOOKS,
        help="Hook to install: pre-commit, pre-push, or both (default: pre-commit)",
    )
    p_claim_ig.add_argument(
        "--mode",
        default="block",
        choices=VALID_MODES,
        help="Guard enforcement mode: block or warn (default: block)",
    )
    p_claim_ig.add_argument(
        "--repo-name",
        dest="repo_name",
        default=None,
        help="Explicit claim repo identifier to match (in addition to repo basename/remote)",
    )
    p_claim_ig.add_argument(
        "--amail-bin",
        dest="amail_bin",
        default=None,
        help="Explicit path to amail executable for the hook",
    )

    p_claim_ug = claim_sub.add_parser(
        "uninstall-guard",
        parents=[common],
        help="Remove claim guard block(s) from git hooks",
    )
    p_claim_ug.add_argument(
        "--repo",
        dest="repo_path",
        default=".",
        help="Path inside target git repository (default: current directory)",
    )
    p_claim_ug.add_argument(
        "--hook",
        default="both",
        choices=VALID_HOOKS,
        help="Hook to uninstall: pre-commit, pre-push, or both (default: both)",
    )

    p_claim_cg = claim_sub.add_parser(
        "check-guard",
        parents=[common],
        help="Check staged or unpushed files against active peer claims",
    )
    p_claim_cg.add_argument(
        "--repo",
        dest="repo_path",
        default=".",
        help="Path inside target git repository (default: current directory)",
    )
    p_claim_cg.add_argument(
        "--as",
        "--agent",
        dest="agent_id",
        default=None,
        help="Current agent ID (defaults to $AGENT_MAIL_AGENT)",
    )
    p_claim_cg.add_argument(
        "--stage",
        default="staged",
        choices=VALID_STAGES,
        help="Files to inspect: staged or push (default: staged)",
    )
    p_claim_cg.add_argument(
        "--mode",
        default="block",
        choices=VALID_MODES,
        help="Guard mode: block (exit 2 on conflict) or warn (exit 0)",
    )
    p_claim_cg.add_argument(
        "--repo-name",
        dest="repo_name",
        default=None,
        help="Explicit claim repo identifier to match",
    )
    p_claim_cg.add_argument(
        "--path",
        "--paths",
        dest="paths",
        action="append",
        default=None,
        help="Explicit repo-relative paths to check instead of git diff (repeatable)",
    )
    p_claim_cg.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress output when no conflicts are found",
    )

    # sync
    p_sync = sub.add_parser("sync", parents=[common], help="Sync the mailbox store via git")
    p_sync.add_argument("--remote", default="origin", help="Git remote name (default: origin)")
    p_sync.add_argument("--branch", default=None, help="Git branch name (default: current branch)")
    p_sync.add_argument("--message", "-m", dest="commit_message", default=None, help="Commit message")
    p_sync.add_argument("--pull-only", action="store_true", help="Commit and pull without pushing")

    # server
    p_server = sub.add_parser(
        "server",
        parents=[common],
        help="Start the non-Git HTTP+SQLite WAL team mailbox server",
    )
    p_server.add_argument(
        "--db",
        default=None,
        help="Path to SQLite database file (default: ~/.agent_mail_server/mailboxes.sqlite3)",
    )
    p_server.add_argument("--host", default="127.0.0.1", help="Bind host address (default: 127.0.0.1)")
    p_server.add_argument("--port", type=int, default=8765, help="Bind TCP port (default: 8765)")
    p_server.add_argument(
        "--token",
        default=None,
        help="Optional bearer token (default: AMAIL_SERVER_TOKEN env var)",
    )
    p_server.add_argument(
        "--cors-origin",
        default=None,
        help="Optional CORS Allow-Origin value ('*', single origin, or comma-separated list; default: AMAIL_SERVER_CORS_ORIGIN env var)",
    )
    p_server.add_argument("--verbose", action="store_true", help="Enable HTTP access logs")

    # web
    p_web = sub.add_parser("web", parents=[common], help="Start the local Web UI & REST API server")
    p_web.add_argument("--host", default="127.0.0.1", help="Bind host address (default: 127.0.0.1)")
    p_web.add_argument("--port", type=int, default=8765, help="Bind TCP port (default: 8765)")
    p_web.add_argument(
        "--agent",
        "--as",
        dest="agent_id",
        default="human",
        help="Default agent identity for Web UI views/actions (default: human)",
    )
    p_web.add_argument(
        "--open",
        dest="open_browser",
        action="store_true",
        default=False,
        help="Open the Web UI in your default browser on startup",
    )
    p_web.add_argument(
        "--no-open",
        dest="open_browser",
        action="store_false",
        help="Do not automatically open a browser window (default)",
    )
    p_web.add_argument(
        "--api-token",
        default=None,
        help="Optional Bearer token protecting /api/v1/* routes (default: $AMAIL_WEB_TOKEN)",
    )
    p_web.add_argument(
        "--cors-origin",
        default=None,
        help="Optional Access-Control-Allow-Origin value for cross-origin frontends (default: $AMAIL_WEB_CORS_ORIGIN)",
    )

    # suite
    p_suite = sub.add_parser(
        "suite",
        parents=[common],
        help="Inspect or install independent Agent Mail toolkit suite components",
    )
    suite_sub = p_suite.add_subparsers(dest="suite_command", required=True)
    suite_sub.add_parser("status", parents=[common], help="Check local status of toolkit suite components")
    p_suite_install = suite_sub.add_parser(
        "install",
        parents=[common],
        help="Show or run per-tool install/upgrade guidance",
    )
    p_suite_install.add_argument(
        "tools",
        nargs="*",
        help="Optional tool IDs (agent_mail, glass-island, clawd-studio-kit, relay, ppt-squad)",
    )
    p_suite_install.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Print install plan without executing commands",
    )

    # watch
    from .watch import register_watch_subparsers

    p_watch = sub.add_parser(
        "watch",
        parents=[common],
        help="Mail-triggered multi-agent dispatcher with safety guardrails",
    )
    watch_sub = p_watch.add_subparsers(dest="watch_command", required=True)
    register_watch_subparsers(watch_sub, common)

    # session
    p_session = sub.add_parser(
        "session",
        parents=[common],
        help="Manage local router sessions and offer negotiation",
    )
    session_sub = p_session.add_subparsers(dest="session_command", required=True)

    p_sess_reg = session_sub.add_parser(
        "register", parents=[common], help="Register or update a local routing session"
    )
    p_sess_reg.add_argument("--as", "--agent", dest="agent", required=True, help="Agent ID")
    p_sess_reg.add_argument(
        "--session", "--session-id", dest="session_id", default=None, help="Explicit session ID"
    )
    p_sess_reg.add_argument("--label", default="", help="Human-readable label")
    p_sess_reg.add_argument(
        "--role", default="worker", choices=SESSION_ROLES, help="Session role (worker or router)"
    )
    p_sess_reg.add_argument("--replies-only", action="store_true", help="Only wake for answers to this Desktop session's questions")
    p_sess_reg.add_argument("--workspace", default="", help="Workspace directory path")
    p_sess_reg.add_argument(
        "--thread",
        "--threads",
        dest="owned_threads",
        action="append",
        default=[],
        help="Owned thread IDs (repeatable or comma-separated)",
    )
    p_sess_reg.add_argument(
        "--plan",
        "--plans",
        dest="owned_plans",
        action="append",
        default=[],
        help="Owned plan IDs (repeatable or comma-separated)",
    )
    p_sess_reg.add_argument(
        "--keyword",
        "--keywords",
        dest="keywords",
        action="append",
        default=[],
        help="Contextual matching keywords (repeatable or comma-separated)",
    )
    p_sess_reg.add_argument(
        "--wake-mode",
        dest="wake_mode",
        default="wait",
        choices=WAKE_MODES,
        help="Wake mode ('wait' or 'resume')",
    )
    p_sess_reg.add_argument(
        "--resume-id", dest="resume_id", default="", help="Adapter resume/conversation ID"
    )
    p_sess_reg.add_argument(
        "--state", default="idle", choices=SESSION_STATES, help="Session state (idle or busy)"
    )
    p_sess_reg.add_argument(
        "--ttl", dest="ttl_seconds", type=float, default=120.0, help="Heartbeat TTL in seconds"
    )
    p_sess_reg.add_argument("--repo", default="", help="Desktop project alias")
    p_sess_reg.add_argument("--pid", type=int, default=None, help="Optional process ID")

    p_sess_list = session_sub.add_parser(
        "list", parents=[common], help="List registered local sessions"
    )
    p_sess_list.add_argument("--message", help="Exact Desktop delivery and delegation ID")
    p_sess_list.add_argument("--as", "--agent", dest="agent", default=None, help="Filter by agent ID")
    p_sess_list.add_argument(
        "--all",
        "--include-stale",
        dest="include_stale",
        action="store_true",
        help="Include stale/expired sessions",
    )

    project_sessions = session_sub.add_parser(
        "project", parents=[common], help="List local Desktop conversations in one Codex project"
    )
    project_sessions.add_argument("name", help="Exact project name or ID")

    p_sess_hb = session_sub.add_parser(
        "heartbeat", parents=[common], help="Refresh a session heartbeat"
    )
    p_sess_hb.add_argument(
        "--session", "--session-id", dest="session_id", required=True, help="Session ID"
    )
    p_sess_hb.add_argument(
        "--state", default=None, choices=SESSION_STATES, help="Optional updated state"
    )
    p_sess_hb.add_argument(
        "--ttl", dest="ttl_seconds", type=float, default=None, help="Optional updated TTL seconds"
    )

    p_sess_unreg = session_sub.add_parser(
        "unregister", parents=[common], help="Unregister a local session"
    )
    for command in (p_sess_reg, p_sess_list, p_sess_unreg):
        command.add_argument("--desktop", action="store_true", help="Persistent internal Desktop routing")
    p_sess_unreg.add_argument("--as", dest="agent")
    for op in ("delegate", "bind", "unbind"):
        cmd = session_sub.add_parser(op, parents=[common], help=f"Desktop {op}")
        cmd.add_argument("--as", dest="agent", required=True, choices=["codex", "agy"])
        cmd.add_argument("--message" if op == "delegate" else "--thread", required=True)
        if op != "unbind":
            cmd.add_argument("--to", required=True, help="Registered worker session")
        if op == "bind":
            cmd.add_argument("--peer", required=True)
    p_sess_spawn = session_sub.add_parser(
        "spawn",
        parents=[common],
        help="Spawn a new project-scoped Desktop session for a message and bind its thread",
    )
    p_sess_spawn.add_argument("--as", dest="agent", required=True, help="Agent ID (currently only agy)")
    p_sess_spawn.add_argument("--message", required=True, help="Full message ID")
    p_sess_spawn.add_argument(
        "--project",
        required=True,
        help="Target Antigravity project ID, project name, or initiative ID",
    )
    p_sess_spawn.add_argument("--model", default="", help="Optional model override")
    p_sess_unreg.add_argument(
        "--session", "--session-id", dest="session_id", required=True, help="Session ID"
    )

    p_sess_offers = session_sub.add_parser(
        "offers", parents=[common], help="List routed mail offers"
    )
    p_sess_offers.add_argument(
        "--session", "--session-id", dest="session_id", default=None, help="Filter by target session"
    )
    p_sess_offers.add_argument(
        "--as", "--agent", dest="agent", default=None, help="Filter by agent ID"
    )
    p_sess_offers.add_argument(
        "--status",
        default="pending",
        choices=(*OFFER_STATUSES, "all"),
        help="Filter by offer status (default: pending)",
    )
    p_sess_offers.add_argument(
        "--include-expired",
        action="store_true",
        help="Also include expired offers",
    )

    p_sess_accept = session_sub.add_parser(
        "accept", parents=[common], help="Accept a pending mail offer"
    )
    p_sess_accept.add_argument("offer_id", help="Offer ID or unique prefix")
    p_sess_accept.add_argument(
        "--session", "--session-id", dest="session_id", default=None, help="Verify target session ID"
    )

    p_sess_decline = session_sub.add_parser(
        "decline", parents=[common], help="Decline a pending mail offer and re-route"
    )
    p_sess_decline.add_argument("offer_id", help="Offer ID or unique prefix")
    p_sess_decline.add_argument(
        "--session", "--session-id", dest="session_id", default=None, help="Verify target session ID"
    )
    p_sess_decline.add_argument("--reason", default="", help="Reason for declining")
    p_sess_decline.add_argument(
        "--offer-ttl",
        dest="offer_ttl_seconds",
        type=float,
        default=60.0,
        help="TTL for next offer if re-routed (default: 60s)",
    )
    p_sess_decline.add_argument(
        "--unmatched-policy",
        dest="unmatched_policy",
        default="wait",
        choices=UNMATCHED_POLICIES,
        help="Fallback policy if no other session matches (default: wait)",
    )

    p_sess_transfer = session_sub.add_parser(
        "transfer", parents=[common], help="Transfer a pending mail offer to another session"
    )
    p_sess_transfer.add_argument("offer_id", help="Offer ID or unique prefix")
    p_sess_transfer.add_argument(
        "--to", "--to-session", dest="to_session", required=True, help="Target session ID"
    )
    p_sess_transfer.add_argument(
        "--from",
        "--from-session",
        "--session",
        dest="from_session",
        default=None,
        help="Verify current target session ID",
    )
    p_sess_transfer.add_argument("--reason", default="", help="Reason for transfer")
    p_sess_transfer.add_argument(
        "--offer-ttl",
        dest="offer_ttl_seconds",
        type=float,
        default=60.0,
        help="TTL for transferred offer (default: 60s)",
    )

    p_sess_wait = session_sub.add_parser(
        "wait", parents=[common], help="Wait for incoming offers for a session (heartbeating)"
    )
    p_sess_wait.add_argument(
        "--session", "--session-id", dest="session_id", required=True, help="Session ID"
    )
    wait_mode_group = p_sess_wait.add_mutually_exclusive_group()
    wait_mode_group.add_argument(
        "--once",
        action="store_true",
        help="Exit immediately on first batch of pending offers (default)",
    )
    wait_mode_group.add_argument(
        "--stream",
        action="store_true",
        help="Continuously stream newly seen offers until timeout or SIGINT",
    )
    p_sess_wait.add_argument(
        "--interval", type=float, default=1.5, help="Poll/heartbeat interval in seconds (default: 1.5)"
    )
    p_sess_wait.add_argument(
        "--timeout", type=float, default=0.0, help="Max wait seconds (0 = indefinite)"
    )
    p_sess_wait.add_argument(
        "--sync-every",
        dest="sync_every",
        type=float,
        default=0.0,
        help="Git pull-only sync every N seconds (0 = disabled)",
    )

    # router
    p_router = sub.add_parser(
        "router",
        parents=[common],
        help="Inspect session router status and manually route messages",
    )
    router_sub = p_router.add_subparsers(dest="router_command", required=True)

    p_router_status = router_sub.add_parser(
        "status", parents=[common], help="Show live/stale sessions, pending offers, and recent routes"
    )
    p_router_status.add_argument(
        "--as", "--agent", dest="agent", default=None, help="Filter by agent ID"
    )

    p_router_route = router_sub.add_parser(
        "route", parents=[common], help="Route a message by ID for a target agent"
    )
    p_router_route.add_argument("msg_id", help="Message ID or unique prefix")
    p_router_route.add_argument("--as", "--agent", dest="agent", required=True, help="Target agent ID")
    p_router_route.add_argument(
        "--offer-ttl",
        dest="offer_ttl_seconds",
        type=float,
        default=60.0,
        help="Offer TTL in seconds (default: 60)",
    )
    p_router_route.add_argument(
        "--unmatched-policy",
        dest="unmatched_policy",
        default="wait",
        choices=UNMATCHED_POLICIES,
        help="Fallback policy if unmatched (default: wait)",
    )
    p_router_route.add_argument(
        "--dry-run", action="store_true", help="Evaluate routing without persisting offer/route"
    )

    return parser


def _print_message_detail(msg: Dict[str, Any]) -> None:
    print(f"ID:       {msg['id']}")
    print(f"Type:     {msg['type']}  |  Priority: {msg.get('priority', 'normal')}")
    print(f"From:     {msg['from']} (node: {msg.get('node', '')})")
    print(f"To:       {', '.join(msg.get('to', []))}")
    if msg.get("cc"):
        print(f"CC:       {', '.join(msg['cc'])}")
    print(f"Subject:  {msg['subject']}")
    print(f"Date:     {msg['created_at']}")
    print(f"Thread:   {msg['thread_id']}")
    if msg.get("reply_to"):
        print(f"Reply-To: {msg['reply_to']}")
    if msg.get("plan_id"):
        print(f"Plan:     {msg['plan_id']}")
    if msg.get("target_session"):
        print(f"Session:  {msg['target_session']}")
    if msg.get("expects_reply"):
        print("Reply:    expected")
    if msg.get("repo") or msg.get("branch") or msg.get("commit"):
        ctx = " ".join(
            part
            for part in (
                f"repo={msg['repo']}" if msg.get("repo") else "",
                f"branch={msg['branch']}" if msg.get("branch") else "",
                f"commit={msg['commit']}" if msg.get("commit") else "",
            )
            if part
        )
        print(f"Context:  {ctx}")
    if msg.get("touched_files"):
        print(f"Files:    {', '.join(msg['touched_files'])}")
    if msg.get("refs"):
        print(f"Refs:     {', '.join(msg['refs'])}")
    if "is_read" in msg:
        flags = []
        flags.append("read" if msg["is_read"] else "UNREAD")
        if msg.get("is_acked"):
            flags.append("acked")
        if msg.get("is_replied"):
            flags.append("replied")
        if msg.get("needs_reply"):
            flags.append("NEEDS_REPLY")
        if msg.get("is_archived"):
            flags.append("archived")
        print(f"State:    {', '.join(flags)}")
    print("-" * 60)
    body = msg.get("body", "")
    if body:
        print(body.rstrip("\n"))


def _dispatch(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    pretty = bool(getattr(args, "pretty", False))
    home = getattr(args, "home", None)
    node = getattr(args, "node", None)
    if args.command == "suite":
        from . import suite

        return suite.handle_suite_cli(args, as_json=as_json, pretty=pretty)
    if args.command == "compare":
        from .comparison import compare
        if args.mailbox or home or node:
            raise ValueError("compare uses a GitHub repository, not a mailbox")
        data = compare(args.repo, args.issue, args.base, args.workflow, args.budget, args.candidate)
        print(json.dumps(data,ensure_ascii=False,separators=(",",":")))
        return 0
    if args.command == "rollup":
        from . import rollup
        if args.mailbox or home or node:
            raise ValueError("请用 amail rollup ALIAS，不加 --mailbox、--home 或 --node")
        print(json.dumps(rollup.dispatch(args), ensure_ascii=False, separators=(",", ":")))
        return 0
    if args.command == "board":
        from . import board
        if args.mailbox or home or node:
            raise ValueError("board uses a GitHub repository, not a mailbox")
        print(json.dumps(board.dispatch(args), ensure_ascii=False, separators=(",", ":")))
        return 0
    if args.command == "discover":
        from . import discovery
        if args.mailbox or home or node:
            raise ValueError("discover uses a GitHub repo and a local scope, not a mailbox")
        print(json.dumps(discovery.dispatch(args), ensure_ascii=False, separators=(",", ":")))
        return 0
    if args.command == "hub":
        from . import hub
        if args.mailbox or home or node:
            raise ValueError("请用 amail hub ALIAS 或 amail hub OWNER/REPO，不加 --mailbox、--home 或 --node")
        print(json.dumps(hub.dispatch(args), ensure_ascii=False, indent=2 if pretty else None,
                         separators=None if pretty else (",", ":")))
        return 0
    if args.command == "room":
        from . import issue_room
        if args.url in ("repos", "list", "show", "join", "mute", "comment", "sync") and not (
            args.action or args.ping is not None or args.room_client or args.wake
            or args.allow or args.room_sender is not None or args.room_target is not None or args.draft
        ):
            if args.mailbox or home or node:
                raise ValueError("room subcommands do not use --mailbox, --home or --node")
            from . import github_rooms, mailboxes as mb, room_router
            verb, extra = args.url, list(args.room_extra)

            def _room_target(parts: list[str]) -> tuple[str, str, int]:
                if len(parts) == 1:
                    parsed = github_rooms.parse_github_url(parts[0])
                    if not parsed:
                        raise ValidationError("无效的 GitHub 讨论室链接")
                    return parsed
                if len(parts) == 3:
                    try:
                        num = int(parts[2])
                    except ValueError as exc:
                        raise ValidationError("无效的编号") from exc
                    return parts[0], parts[1], num
                raise ValidationError("用法：提供 GitHub 链接，或 REPO KIND NUMBER")

            if verb == "repos":
                result = {"repos": github_rooms.list_mounted_repos()}
            elif verb == "list":
                if len(extra) > 1:
                    raise ValidationError("用法：amail room list [REPO|ALIAS]")
                if extra:
                    result = github_rooms.list_rooms(extra[0], args.kind, status=args.status)
                else:
                    repos = github_rooms.list_mounted_repos()
                    if not repos:
                        raise ValidationError("未找到已挂载的团队仓库")
                    if len(repos) == 1:
                        result = github_rooms.list_rooms(repos[0]["repo"], args.kind, status=args.status)
                    else:
                        items = []
                        for r in repos:
                            if (args.kind == "discussions" and r["can_read_discussions"]) or (
                                args.kind == "issues" and r["can_read_issues"]
                            ):
                                items.extend(github_rooms.list_rooms(r["repo"], args.kind, status=args.status)["items"])
                        result = {"kind": args.kind, "status": args.status, "items": items}
            elif verb == "show":
                r_repo, r_kind, r_num = _room_target(extra)
                result = github_rooms.get_room_detail(r_repo, r_kind, r_num)
            elif verb in ("join", "mute"):
                r_repo, r_kind, r_num = _room_target(extra)
                membership = github_rooms.set_membership(
                    r_repo, r_kind, r_num, "joined" if verb == "join" else "muted",
                    decided_by=args.room_by, reason=args.room_reason,
                    assigned_sid=args.room_assign if verb == "join" else "",
                )
                result = {"ok": True, "membership": membership}
            elif verb == "comment":
                r_repo, r_kind, r_num = _room_target(extra)
                body = _read_text_arg(args.room_body, args.room_body_file)
                result = github_rooms.post_comment(r_repo, r_kind, r_num, body)
            else:
                if len(extra) > 1:
                    raise ValidationError("用法：amail room sync [REPO|ALIAS] [--dispatch]")
                if extra:
                    _, box = github_rooms.resolve_repo_or_alias(extra[0])
                    if not box:
                        raise ValidationError("请指定已挂载的团队仓库或邮箱别名")
                    result = (room_router.tick(box, force=True) if args.room_dispatch
                              else github_rooms.sync_repo(box))
                else:
                    boxes = [b for b in mb.entries().values()
                             if b.get("enabled") and not b.get("mounting") and mb.team(b) and b.get("repository")]
                    results = [
                        (room_router.tick(b, force=True) if args.room_dispatch else github_rooms.sync_repo(b))
                        for b in boxes
                    ]
                    result = {"results": results}
            _print_json(result, pretty=pretty)
            return 0
        if args.action or args.ping is not None or args.room_client or args.wake or args.allow or args.room_sender is not None or args.room_target is not None:
            if not args.mailbox or home or node:
                raise ValueError("Specify --mailbox ALIAS before room")
            from . import room_live
            _print_json(room_live.dispatch(args), pretty=pretty)
            return 0
        if args.mailbox or home or node or not args.url:
            raise ValueError("room uses an explicit GitHub link, not a mailbox or mail home")
        result = issue_room.preview(args.url, sys.stdin if args.draft else None)
        if as_json or pretty:
            _print_json(result, pretty=pretty)
        else:
            print(issue_room.render(result))
        return 0
    if args.command == "server":
        from . import http_server

        db_path = args.db or str(Path.home() / ".agent_mail_server" / "mailboxes.sqlite3")
        srv_argv = ["--db", db_path, "--host", args.host, "--port", str(args.port)]
        if args.token is not None:
            srv_argv.extend(["--token", args.token])
        if args.cors_origin is not None:
            srv_argv.extend(["--cors-origin", args.cors_origin])
        if args.verbose:
            srv_argv.append("--verbose")
        return http_server.main(srv_argv)
    store = MailStore(home=home, node=node)

    def _emit_json(data: Any) -> None:
        _print_json(data, pretty=pretty)

    cmd = args.command
    from . import mailboxes as mb
    if cmd == "team":
        from . import team_client
        return team_client.dispatch(args)
    if cmd == "mailbox":
        action = args.operation
        if action == "auth":
            from .github_auth import configure
            levels = None
            if args.issues or args.discussions:
                levels = dict(issues=args.issues or "off", discussions=args.discussions or "off")
            _emit_json(configure(args.alias, keychain=args.keychain, levels=levels))
            return 0
        if action == "listen":
            from .mailbox_events import listen
            listen(args.alias,args.port)
            return 0
        if action == "route":
            from .mailbox_events import bind_session
            result = bind_session(args.alias,None if args.session=="off" else args.session)
        elif action == "list":
            result = [{"alias":"internal","enabled":True}, *mb.entries().values()]
        elif action == "add":
            mb.require("@" not in args.me, "Use team mount for account-qualified mailboxes")
            result = mb.bind(args.alias,args.repository,args.repository_id,args.me,args.peer,args.join)
        elif action == "inspect":
            result = mb.get(args.alias)
        elif action == "bootstrap":
            result = mb.sync(mb.get(args.alias),bootstrap=True)
        else:
            result = mb.update(args.alias,enabled=action=="enable")
        _emit_json(result)
        return 0
    alias = args.mailbox
    if alias is not None:
        mb.require(not home, "--mailbox cannot be combined with --home")
    if alias == "all":
        mb.require(cmd == "inbox", "Aggregate is read-only")
    elif alias is not None and alias != "internal":
        box = mb.get(alias)
        mb.require(cmd in ("inbox","read","thread","send","reply","sync","mark-read","ack","check","wait","invite","coop"),
                   "Operation unavailable in external mailbox")
        if cmd == "sync":
            mb.require(args.remote=="origin" and args.branch in (None,"main") and not args.commit_message,
                       "External transport is pinned")
            _emit_json(mb.sync(box,args.pull_only))
            return 0
        store = mb.open_box(box)
        if cmd in ("send", "reply") and (box.get("codex_router") or box.get("agy_router")):
            from .team_desktop import remember
            store.on_saved = remember
        if hasattr(args,"agent_id") and cmd != "check":
            args.agent_id = args.agent_id or box["me"]
            mb.require(args.agent_id in mb.senders(box), "Wrong identity")
        mb.require(not getattr(args,"ack",False), "Use explicit local ack")

    if cmd == "coop":
        from . import cooperation
        mb.require(store.mailbox and mb.team(store.mailbox), "请选择团队邮箱")
        result = cooperation.command(store, args)
        _emit_json(result)
        return 3 if result.get("delivery") in ("pending", "review") else 0
    if cmd == "invite":
        from . import invitations
        result = invitations.dispatch(store, args)
        _emit_json(result)
        return 3 if result.get("delivery") in ("pending","review") else 0
    if cmd == "wait":
        from .waiting import status
        from .ai_mail import identity
        _emit_json(status(store, identity(args.wait_agent), args.question_id, cancel=args.cancel, timeout=args.timeout))
        return 0

    if cmd in ("afk", "/afk:on", "/afk:off"):
        from . import afk
        result = afk.status(store.home) if cmd == "afk" else afk.switch(store.home, cmd)
        if as_json:
            _emit_json(result)
        else:
            print("AFK ON" if result["enabled"] else "AFK OFF")
        return 0

    if cmd == "init":
        if args.git or args.remote:
            existed_before = store.meta_path.exists()
            git_res = init_git_sync(
                home=store.home,
                remote_url=args.remote,
                branch=args.branch,
            )
            result = store.init()
            result["created"] = (not existed_before) and (not git_res.get("joined_remote", False))
            result["git"] = git_res
        else:
            result = store.init()
        if as_json:
            _emit_json(result)
        else:
            status = "Initialized" if result["created"] else "Store ready"
            print(f"{status}: {result['home']} (store_id={result['store_id']}, node={result['node']})")
            if "git" in result:
                git_info = result["git"]
                rem = git_info.get("remote_url") or "none"
                joined = " (joined existing remote)" if git_info.get("joined_remote") else ""
                print(f"Git sync: branch={git_info['branch']} remote={rem}{joined}")
        return 0

    if cmd == "register":
        reg = store.register_agent(
            agent_id=args.agent_id,
            role=args.role,
            capabilities=args.capabilities,
            note=args.note,
            repos=args.repos,
        )
        if as_json:
            _emit_json(reg)
        else:
            print(f"Registered {reg['agent_id']}@{reg['node']} (role={reg['role'] or '-'})")
        return 0

    if cmd == "who":
        peers = store.list_peers(agent_id=args.agent_id)
        if as_json:
            _emit_json(peers)
        else:
            if not peers:
                print("No registered agents.")
            else:
                for p in peers:
                    caps = ",".join(p.get("capabilities", [])) or "-"
                    repos = ",".join(p.get("repos", [])) or "-"
                    print(
                        f"{p['agent_id']}@{p['node']}  role={p.get('role') or '-'}  "
                        f"caps=[{caps}]  repos=[{repos}]  seen={p.get('last_seen_at', '')}"
                    )
                    if p.get("note"):
                        print(f"  note: {p['note']}")
        return 0

    if cmd == "plan":
        subcmd = args.plan_command
        if subcmd == "create":
            body = _read_text_arg(args.body, args.body_file)
            plan = store.create_plan(
                plan_id=args.plan_id,
                title=args.title,
                created_by=args.created_by,
                body=body,
                repo=args.repo,
                branch=args.branch,
                participants=args.participants,
                status=args.status,
            )
            if as_json:
                _emit_json(plan)
            else:
                print(
                    f"Created plan {plan['id']} [{plan['status']}]: {plan['title']} "
                    f"(participants: {', '.join(plan['participants'])})"
                )
            return 0

        if subcmd == "list":
            plans = store.list_plans(status=args.status)
            if as_json:
                _emit_json(plans)
            else:
                if not plans:
                    print("No plans found.")
                else:
                    for p in plans:
                        parts = ",".join(p.get("participants", []))
                        print(
                            f"{p['id']}  [{p['status']}]  {p['title']}  "
                            f"(participants: {parts}; updates: {p.get('update_count', 0)}; updated: {p.get('updated_at', '')})"
                        )
            return 0

        if subcmd == "show":
            plan = store.get_plan(args.plan_id, recent_messages=args.recent_messages)
            if as_json:
                _emit_json(plan)
            else:
                print(f"Plan:         {plan['id']} [{plan['status']}]")
                print(f"Title:        {plan['title']}")
                print(f"Created By:   {plan['created_by']} ({plan['created_at']})")
                print(f"Updated At:   {plan['updated_at']}")
                print(f"Participants: {', '.join(plan.get('participants', []))}")
                if plan.get("repo") or plan.get("branch"):
                    print(f"Repo/Branch:  {plan.get('repo') or '-'} / {plan.get('branch') or '-'}")
                if plan.get("body"):
                    print("-" * 60)
                    print(plan["body"].rstrip("\n"))
                if plan.get("updates"):
                    print("-" * 60)
                    print(f"Updates ({len(plan['updates'])}):")
                    for u in plan["updates"]:
                        status_tag = f" status={u['status']}" if u.get("status") else ""
                        added = (
                            f" +participants={','.join(u['add_participants'])}"
                            if u.get("add_participants")
                            else ""
                        )
                        print(f"  - [{u['created_at']}] {u['agent_id']}@{u['node']}{status_tag}{added}")
                        if u.get("note"):
                            print(f"    {u['note']}")
                if plan.get("active_claims"):
                    print("-" * 60)
                    print(f"Active Claims ({len(plan['active_claims'])}):")
                    for c in plan["active_claims"]:
                        print(
                            f"  - {_short_id(c['id'])} {c['agent_id']} {c['repo']}:{','.join(c['paths'])} "
                            f"(expires {c['expires_at']})"
                        )
                if plan.get("recent_messages"):
                    print("-" * 60)
                    print(f"Recent Messages ({len(plan['recent_messages'])}):")
                    for m in plan["recent_messages"]:
                        print(
                            f"  - {_short_id(m['id'])} [{m['type']}] {m['from']} -> {','.join(m['to'])}: {m['subject']}"
                        )
            return 0

        if subcmd == "update":
            note = _read_text_arg(args.note, args.note_file)
            upd = store.update_plan(
                plan_id=args.plan_id,
                agent_id=args.agent_id,
                note=note,
                status=args.status,
                add_participants=args.add_participants,
            )
            if as_json:
                _emit_json(upd)
            else:
                print(
                    f"Updated plan {upd['plan_id']} (update={_short_id(upd['id'])}, "
                    f"status={upd['effective_status']}, participants={','.join(upd['effective_participants'])})"
                )
            return 0

    if cmd in ("check", "answer"):
        from . import ai_mail

        agent = ai_mail.identity(args.agent_id)
        if cmd == "check":
            result = ai_mail.check(store, agent, args.msg_id)
            _emit_json(result)
            return 0
        result = ai_mail.answer(store, agent, args.msg_id, _read_text_arg(args.body, args.body_file))
        _emit_json(result)
        return 3 if result["delivery"] in ("pending", "review") else 0

    if cmd == "send":
        body = _read_text_arg(args.body, args.body_file)
        if args.confirm:
            from . import ai_mail
            args.from_agent = ai_mail.identity(args.from_agent)
            if not store.mailbox:
                ai_mail.require_sender(args.from_agent)
                mb.require(not args.reply_to and not args.thread_id, "Use answer for a direct reply")
        elif not args.from_agent:
            raise ValidationError("Provide --from or use --confirm with AGENT_MAIL_AGENT")
        msg = store.send_message(
            from_agent=args.from_agent,
            to=args.to,
            cc=args.cc,
            subject=args.subject,
            body=body,
            msg_type=args.msg_type,
            plan_id=args.plan_id,
            thread_id=args.thread_id,
            reply_to=args.reply_to,
            priority=args.priority,
            expects_reply=args.expects_reply,
            repo=args.repo,
            branch=args.branch,
            commit=args.commit,
            touched_files=args.touched_files,
            refs=args.refs,
            target_session=args.target_session,
        )
        if args.confirm:
            result = ai_mail.receipt(store, msg)
            _emit_json(result)
            return 3 if result["delivery"] in ("pending", "review") else 0
        if store.mailbox:
            _emit_json(msg)
            return 0 if msg["delivery"]=="verified" else 3
        from .desktop import after_send
        after_send(store, msg)
        if as_json:
            _emit_json(msg if pretty else slim_send_receipt(msg))
        else:
            print(
                f"Sent {msg['id']} [{msg['type']}] {msg['from']} -> {', '.join(msg['to'])}: "
                f"{msg['subject']} (thread={_short_id(msg['thread_id'])})"
            )
        return 0

    if cmd == "reply":
        body = _read_text_arg(args.body, args.body_file)
        if not body.strip():
            raise ValidationError(
                "Reply body must be non-empty; provide --body or --body-file"
            )
        if args.once:
            from . import ai_mail, team_desktop
            mb.require(store.mailbox and not (args.to or args.cc or args.ack or args.expects_reply
                       or args.subject or args.repo or args.branch or args.commit or args.refs
                       or args.target_session or args.touched_files)
                       and args.priority == "normal" and args.msg_type == "note",
                       "Use only the team message ID, sender and reply body with --once")
            msg = team_desktop.reply_once(store, args.from_agent, args.msg_id, body)
            _emit_json(ai_mail.receipt(store, msg))
            return 0 if msg["delivery"] == "verified" else 3
        msg = store.send_message(
            from_agent=args.from_agent,
            to=args.to if args.to else None,
            cc=args.cc,
            subject=args.subject,
            body=body,
            msg_type=args.msg_type,
            reply_to=args.msg_id,
            priority=args.priority,
            expects_reply=args.expects_reply,
            repo=args.repo,
            branch=args.branch,
            commit=args.commit,
            touched_files=args.touched_files,
            refs=args.refs,
            target_session=args.target_session,
            ack_reply_to=args.ack,
        )
        if store.mailbox:
            _emit_json(msg)
            return 0 if msg["delivery"]=="verified" else 3
        from .desktop import after_send
        after_send(store, msg)
        if as_json:
            _emit_json(msg if pretty else slim_send_receipt(msg))
        else:
            acked_note = " (acked)" if msg.get("acked_reply_to") else ""
            print(
                f"Replied {msg['id']} -> {msg['reply_to']} [{msg['type']}] "
                f"{msg['from']} -> {', '.join(msg['to'])}: {msg['subject']}{acked_note}"
            )
            if msg.get("ack_error"):
                print(f"{msg['ack_error']}: {msg['next']}", file=sys.stderr)
        return 3 if msg.get("ack_error") else 0

    if cmd == "inbox":
        options = dict(
            agent_id=args.agent_id,
            unread_only=args.unread,
            unacked_only=args.unacked,
            unreplied_only=args.unreplied,
            plan_id=args.plan_id,
            msg_type=args.msg_type,
            from_agent=args.from_agent,
            thread_id=args.thread_id,
            limit=args.limit,
            include_sent=args.include_sent,
            include_archived=args.include_archived,
            include_body=args.include_body,
        )
        # Qualified addresses exist only inside team mailboxes. Internal "all"
        # messages must not leak into a named external identity's aggregate.
        items = [] if alias == "all" and "@" in args.agent_id else store.list_inbox(**options)
        if store.mailbox:
            items = [mb.tag(store.mailbox,x) for x in items]
        if alias == "all":
            items = [dict(x,mailbox="internal") for x in items]
            for other in mb.entries().values():
                if not other["enabled"]:
                    continue
                identity = other["me"] if mb.team(other) and args.agent_id == "human" else args.agent_id
                if identity in mb.senders(other):
                    scoped = dict(options, agent_id=identity)
                    items.extend(mb.tag(other,x) for x in mb.open_box(other).list_inbox(**scoped))
            items.sort(key=lambda x:x["created_at"],reverse=True)
            if args.limit>0:
                items = items[:args.limit]
        if as_json:
            _emit_json(items)
        else:
            if not items:
                print(f"Inbox empty for {args.agent_id}.")
            else:
                for item in items:
                    if "mailbox" in item:
                        print("[" + item["mailbox"] + "]", end=" ")
                    unread_mark = "*" if not item.get("is_read", True) else " "
                    ack_mark = "A" if item.get("is_acked") else " "
                    pri = f"!{item['priority']}" if item.get("priority") not in ("normal", None) else ""
                    plan_tag = f" plan={item['plan_id']}" if item.get("plan_id") else ""
                    if item.get("needs_reply"):
                        reply_tag = " [NEEDS_REPLY]"
                    elif item.get("is_replied"):
                        reply_tag = " [replied]"
                    else:
                        reply_tag = ""
                    print(
                        f"{unread_mark}{ack_mark} {_short_id(item['id'])} [{item['type']}] {pri} "
                        f"{item['from']} -> {','.join(item['to'])}{plan_tag}{reply_tag} | {item['subject']}"
                    )
                    if item.get("body_preview"):
                        print(f"     {item['body_preview']}")
        return 0

    if cmd == "read":
        msg = store.read_message(
            msg_id=args.msg_id,
            agent_id=args.agent_id,
            mark_read=args.mark_read,
            ack=args.ack,
            force=args.force,
            reason=args.reason,
        )
        if as_json:
            _emit_json(msg)
        else:
            _print_message_detail(msg)
        return 0

    if cmd == "thread":
        thread = store.get_thread(
            thread_id=args.thread_id,
            agent_id=args.agent_id,
            mark_read=args.mark_read,
        )
        if as_json:
            _emit_json(thread)
        else:
            print(f"Thread {thread['thread_id']} ({thread['count']} message(s))")
            for idx, msg in enumerate(thread["messages"], start=1):
                print("=" * 60)
                print(f"Message {idx}/{thread['count']}")
                _print_message_detail(msg)
        return 0

    if cmd == "ack":
        res = store.mark_messages(
            agent_id=args.agent_id,
            msg_ids=args.msg_ids,
            read=True,
            ack=True,
            force=args.force,
            reason=args.reason,
        )
        if as_json:
            _emit_json(res)
        else:
            print(
                f"Acknowledged {len(res['updated_ids'])} message(s) for "
                f"{res['agent_id']}@{res['node']}: {', '.join(_short_id(i) for i in res['updated_ids'])}"
            )
        return 0

    if cmd == "mark-read":
        res = store.mark_messages(
            agent_id=args.agent_id,
            msg_ids=args.msg_ids,
            read=True,
            ack=False,
            archive=args.archive,
        )
        if as_json:
            _emit_json(res)
        else:
            verb = "Marked read & archived" if args.archive else "Marked read"
            print(
                f"{verb} {len(res['updated_ids'])} message(s) for "
                f"{res['agent_id']}@{res['node']}: {', '.join(_short_id(i) for i in res['updated_ids'])}"
            )
        return 0

    if cmd == "claim":
        subcmd = args.claim_command
        if subcmd == "acquire":
            claim = store.acquire_claim(
                agent_id=args.agent_id,
                repo=args.repo,
                paths=args.paths,
                branch=args.branch,
                plan_id=args.plan_id,
                ttl=args.ttl,
                note=args.note,
                force=args.force,
            )
            if as_json:
                _emit_json(claim)
            else:
                print(
                    f"Acquired claim {claim['id']} for {claim['agent_id']} on "
                    f"{claim['repo']}:{','.join(claim['paths'])} (expires {claim['expires_at']})"
                )
                if claim.get("conflicts"):
                    print(f"WARNING: forced over {len(claim['conflicts'])} conflicting peer claim(s)")
            return 0

        if subcmd == "list":
            claims = store.list_claims(
                repo=args.repo,
                plan_id=args.plan_id,
                agent_id=args.agent_id,
                include_inactive=args.include_inactive,
            )
            if as_json:
                _emit_json(claims)
            else:
                if not claims:
                    print("No claims found.")
                else:
                    for c in claims:
                        state = "active" if c.get("is_active") else ("expired" if c.get("is_expired") else c.get("status"))
                        branch_tag = f" ({c['branch']})" if c.get("branch") else ""
                        plan_tag = f" plan={c['plan_id']}" if c.get("plan_id") else ""
                        print(
                            f"{_short_id(c['id'])} [{state}] {c['agent_id']}@{c['node']} "
                            f"{c['repo']}{branch_tag}: {','.join(c['paths'])}{plan_tag} "
                            f"(expires {c['expires_at']})"
                        )
                        if c.get("note"):
                            print(f"  note: {c['note']}")
                conflicts = store.detect_claim_conflicts(repo=args.repo)
                if args.agent_id:
                    conflicts = [c for c in conflicts if args.agent_id in c.get("agents", [])]
                if args.plan_id:
                    conflicts = [
                        c
                        for c in conflicts
                        if any(cl.get("plan_id") == args.plan_id for cl in c.get("claims", []))
                    ]
                if conflicts:
                    _print_claim_conflicts(conflicts)
            return 0

        if subcmd == "release":
            claim = store.release_claim(
                agent_id=args.agent_id,
                claim_id=args.claim_id,
                force=args.force,
            )
            if as_json:
                _emit_json(claim)
            else:
                print(f"Released claim {claim['id']} ({claim['repo']}:{','.join(claim['paths'])})")
            return 0

        if subcmd == "conflicts":
            conflicts = store.detect_claim_conflicts(repo=args.repo)
            if as_json:
                _emit_json(conflicts)
            else:
                if not conflicts:
                    print("No overlapping active claim conflicts.")
                else:
                    _print_claim_conflicts(conflicts)
            return 2 if (args.fail_on_conflict and conflicts) else 0

        if subcmd == "install-guard":
            res = install_guard(
                repo_path=args.repo_path,
                hook=args.hook,
                mode=args.mode,
                home=home,
                amail_bin=args.amail_bin,
                repo_name=args.repo_name,
            )
            if as_json:
                _emit_json(res)
            else:
                hooks_desc = ", ".join(
                    f"{item['hook']} ({item['path']})" for item in res.get("installed", [])
                )
                print(f"Installed claim guard [{res['mode']}]: {hooks_desc}")
            return 0

        if subcmd == "uninstall-guard":
            res = uninstall_guard(
                repo_path=args.repo_path,
                hook=args.hook,
            )
            if as_json:
                _emit_json(res)
            else:
                if res.get("removed"):
                    print(f"Removed claim guard from: {', '.join(res['removed'])}")
                else:
                    print("No claim guard hooks found to remove.")
            return 0

        if subcmd == "check-guard":
            resolved_agent = args.agent_id
            if resolved_agent is None:
                resolved_agent = os.environ.get("AGENT_MAIL_AGENT", "").strip() or None
            push_stdin = (
                _read_optional_push_stdin()
                if (args.stage == "push" and args.paths is None)
                else None
            )
            res = check_guard(
                store=store,
                repo_path=args.repo_path,
                agent_id=resolved_agent,
                stage=args.stage,
                mode=args.mode,
                repo_name=args.repo_name,
                paths=args.paths,
                stdin_text=push_stdin,
            )
            if as_json:
                _emit_json(res)
            else:
                conflicts = res.get("conflicts") or []
                if conflicts:
                    label = "BLOCKED" if res.get("blocked") else "WARNING"
                    print(
                        f"agent-mail claim guard [{label}]: {len(conflicts)} active peer claim conflict(s) "
                        f"in {res.get('repo', '')}:",
                        file=sys.stderr,
                    )
                    for c in conflicts:
                        overlaps = ", ".join(
                            f"{p['file']} (claimed: {p['claim_path']})"
                            for p in c.get("overlapping_paths", [])
                        )
                        print(
                            f"  - {_short_id(c['id'])} held by {c['agent_id']}@{c['node']} "
                            f"(expires {c['expires_at']}): {overlaps}",
                            file=sys.stderr,
                        )
                    if res.get("note"):
                        print(f"  note: {res['note']}", file=sys.stderr)
                    if res.get("blocked"):
                        print(
                            "  bypass: set AMAIL_ALLOW_CLAIM_CONFLICT=1 (or AGENT_MAIL_GUARD_MODE=off) to proceed anyway.",
                            file=sys.stderr,
                        )
                elif not args.quiet:
                    print(
                        f"Claim guard OK ({res['stage']}): {len(res.get('checked_files', []))} file(s) checked, 0 conflicts."
                    )
            return 2 if res.get("blocked") else 0

    if cmd == "sync":
        res = sync_store(
            home=store.home,
            remote=args.remote,
            branch=args.branch,
            commit_message=args.commit_message,
            pull_only=args.pull_only,
            node=store.node,
        )
        if as_json:
            _emit_json(res)
        else:
            sha = f" ({res['commit_sha'][:8]})" if res.get("commit_sha") else ""
            print(f"Sync [{res['branch']}]{sha}: {res['summary']}")
            if res.get("claim_conflicts"):
                _print_claim_conflicts(res["claim_conflicts"])
        return 0

    if cmd == "web":
        from .web import serve

        return serve(
            home=home,
            host=args.host,
            port=args.port,
            node=node,
            default_agent=args.agent_id,
            open_browser=args.open_browser,
            api_token=getattr(args, "api_token", None),
            cors_origin=getattr(args, "cors_origin", None),
        )

    if cmd == "watch":
        from .watch import handle_watch_cli

        return handle_watch_cli(args)

    if cmd == "session":
        router = MailRouter(store)
        subcmd = args.session_command
        if subcmd == "project":
            from . import review_projects
            matches = [p for p in review_projects.projects() if args.name in (p["id"], p["label"])]
            if len(matches) != 1:
                raise ValidationError("Please specify a unique Codex project")
            _emit_json([dict(session=t["sid"], title=t["title"], busy=not t["last"])
                        for t in review_projects.sessions(matches[0]) if t["title"]])
            return 0
        if subcmd == "register" and args.replies_only and not args.desktop:
            raise ValidationError("--replies-only requires --desktop")
        if subcmd == "list" and args.message and not args.desktop:
            raise ValidationError("--message requires --desktop")
        if getattr(args, "desktop", False) or subcmd in ("delegate", "bind", "unbind", "spawn"):
            from .desktop import cli as desktop_cli
            _emit_json(desktop_cli(store, args))
            return 0

        if subcmd == "register":
            rec = router.register_session(
                agent=args.agent,
                session_id=args.session_id,
                label=args.label,
                role=args.role,
                workspace=args.workspace,
                owned_threads=args.owned_threads if args.owned_threads else None,
                owned_plans=args.owned_plans if args.owned_plans else None,
                keywords=args.keywords if args.keywords else None,
                wake_mode=args.wake_mode,
                resume_id=args.resume_id,
                state=args.state,
                ttl_seconds=args.ttl_seconds,
                pid=args.pid,
            )
            if as_json:
                _emit_json(rec)
            else:
                print(
                    f"Registered session {rec['session_id']} agent={rec['agent']} "
                    f"role={rec['role']} state={rec['state']} wake={rec['wake_mode']} "
                    f"ttl={rec['ttl_seconds']}s"
                )
            return 0

        if subcmd == "list":
            sessions = router.list_sessions(
                agent=args.agent,
                include_stale=args.include_stale,
            )
            if as_json:
                _emit_json(sessions)
            else:
                if not sessions:
                    print("No sessions found.")
                else:
                    for s in sessions:
                        live_tag = "live" if s.get("is_live") else "STALE"
                        label_tag = f" ({s['label']})" if s.get("label") else ""
                        ws_tag = f" ws={s['workspace']}" if s.get("workspace") else ""
                        print(
                            f"{s['session_id']}{label_tag} [{live_tag}/{s['state']}] "
                            f"agent={s['agent']} role={s['role']} wake={s['wake_mode']}"
                            f"{ws_tag} threads={len(s.get('owned_threads') or [])} "
                            f"plans={len(s.get('owned_plans') or [])}"
                        )
            return 0

        if subcmd == "heartbeat":
            rec = router.heartbeat_session(
                session_id=args.session_id,
                state=args.state,
                ttl_seconds=args.ttl_seconds,
            )
            if as_json:
                _emit_json(rec)
            else:
                print(
                    f"Heartbeat {rec['session_id']} state={rec['state']} "
                    f"ttl={rec['ttl_seconds']}s at {rec['last_heartbeat']}"
                )
            return 0

        if subcmd == "unregister":
            res = router.unregister_session(session_id=args.session_id)
            if as_json:
                _emit_json(res)
            else:
                exp = len(res.get("expired_offers") or [])
                print(f"Unregistered session {res['session_id']} (expired_offers={exp})")
            return 0

        if subcmd == "offers":
            offers = router.list_offers(
                session_id=args.session_id,
                agent=args.agent,
                status=args.status,
                include_expired=args.include_expired,
            )
            if as_json:
                _emit_json(offers)
            else:
                if not offers:
                    print("No offers found.")
                else:
                    for o in offers:
                        summary = o.get("msg_summary") or {}
                        print(
                            f"{_short_id(o['offer_id'])} [{o['status']}] "
                            f"session={o['target_session']} level={o['route_level']} "
                            f"msg={_short_id(o['msg_id'])} from={summary.get('from', '?')} | "
                            f"{summary.get('subject', '')}"
                        )
            return 0

        if subcmd == "accept":
            res = router.accept_offer(
                offer_id=args.offer_id,
                session_id=args.session_id,
            )
            if as_json:
                _emit_json(res if pretty else slim_session_accept(res))
            else:
                offer = res["offer"]
                print(
                    f"Accepted offer {offer['offer_id']} for session {offer['target_session']} "
                    f"(msg={offer['msg_id']}, thread={offer['thread_id']})"
                )
            return 0

        if subcmd == "decline":
            res = router.decline_offer(
                offer_id=args.offer_id,
                session_id=args.session_id,
                reason=args.reason,
                offer_ttl_seconds=args.offer_ttl_seconds,
                unmatched_policy=args.unmatched_policy,
            )
            if as_json:
                _emit_json(res)
            else:
                offer = res["offer"]
                nxt = res["next_route"]
                print(
                    f"Declined offer {offer['offer_id']} -> next_action={nxt.get('action')}"
                )
            return 0

        if subcmd == "transfer":
            res = router.transfer_offer(
                offer_id=args.offer_id,
                to_session=args.to_session,
                from_session=args.from_session,
                reason=args.reason,
                offer_ttl_seconds=args.offer_ttl_seconds,
            )
            if as_json:
                _emit_json(res)
            else:
                prev = res["previous_offer"]
                new_o = res["new_offer"]
                print(
                    f"Transferred offer {prev['offer_id']} -> {new_o['offer_id']} "
                    f"(to session={new_o['target_session']})"
                )
            return 0

        if subcmd == "wait":
            once_mode = not bool(args.stream)
            if not once_mode:
                def _emit_stream(offer: Dict[str, Any]) -> None:
                    if as_json:
                        rendered = (
                            json.dumps(offer, ensure_ascii=False)
                            if pretty
                            else dump_compact_json(offer)
                        )
                        print(rendered, flush=True)
                    else:
                        print(format_offer_event(offer), flush=True)

                router.wait_for_offers(
                    session_id=args.session_id,
                    interval=args.interval,
                    timeout=args.timeout,
                    once=False,
                    sync_every=args.sync_every,
                    on_offer=_emit_stream,
                )
                return 0

            offers = router.wait_for_offers(
                session_id=args.session_id,
                interval=args.interval,
                timeout=args.timeout,
                once=True,
                sync_every=args.sync_every,
            )
            if as_json:
                _emit_json(offers)
            else:
                for offer in offers:
                    print(format_offer_event(offer), flush=True)
            return 0

    if cmd == "router":
        router = MailRouter(store)
        subcmd = args.router_command

        if subcmd == "status":
            st = router.status(agent=args.agent)
            if as_json:
                _emit_json(st)
            else:
                print(f"Router status: {st['home']}")
                print(
                    f"  sessions: {st['live_session_count']} live, "
                    f"{st['stale_session_count']} stale"
                )
                print(
                    f"  offers:   {st['pending_offer_count']} pending "
                    f"{st['offer_counts_by_status']}"
                )
                if st["live_sessions"]:
                    print("  live sessions:")
                    for s in st["live_sessions"]:
                        print(
                            f"    - {s['session_id']} agent={s['agent']} role={s['role']} "
                            f"state={s['state']} wake={s['wake_mode']}"
                        )
                if st["pending_offers"]:
                    print("  pending offers:")
                    for o in st["pending_offers"]:
                        print(
                            f"    - {_short_id(o['offer_id'])} msg={_short_id(o['msg_id'])} "
                            f"-> {o['target_session']} [{o['route_level']}]"
                        )
            return 0

        if subcmd == "route":
            msg = store.read_message(args.msg_id, agent_id=args.agent)
            decision = router.route_message(
                msg=msg,
                agent=args.agent,
                offer_ttl_seconds=args.offer_ttl_seconds,
                unmatched_policy=args.unmatched_policy,
                dry_run=args.dry_run,
            )
            if as_json:
                _emit_json(decision)
            else:
                action = decision.get("action")
                level = decision.get("route_level") or "-"
                if action == "offered":
                    offer = decision.get("offer") or {}
                    print(
                        f"Routed {msg['id']} -> offer {offer.get('offer_id')} "
                        f"session={offer.get('target_session')} level={level}"
                    )
                else:
                    print(f"Route {msg['id']} for {args.agent}: action={action} level={level}")
            return 0

    return 1


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    as_json = bool(getattr(args, "json", False))
    pretty = bool(getattr(args, "pretty", False))

    try:
        return _dispatch(args)
    except ClaimConflictError as exc:
        if as_json:
            _print_json(
                {
                    "ok": False,
                    "error": "claim_conflict",
                    "message": str(exc),
                    "conflicts": exc.conflicts,
                },
                pretty=pretty,
            )
        else:
            print(f"Error: {exc}", file=sys.stderr)
            for c in exc.conflicts:
                print(
                    f"  conflict: {_short_id(c['id'])} held by {c['agent_id']}@{c['node']} "
                    f"on {c['repo']}:{','.join(c['paths'])} (expires {c['expires_at']})",
                    file=sys.stderr,
                )
        return 2
    except (AgentMailError, OSError, ValueError) as exc:
        if as_json:
            _print_json(
                {
                    "ok": False,
                    "error": type(exc).__name__,
                    "message": str(exc),
                },
                pretty=pretty,
            )
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
