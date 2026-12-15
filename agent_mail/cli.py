from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional, Sequence

from . import __version__
from .models import MESSAGE_TYPES, PLAN_STATUSES, PRIORITIES
from .store import AgentMailError, ClaimConflictError, MailStore
from .sync import init_git_sync, sync_store


def _read_text_arg(inline: Optional[str], file_path: Optional[str]) -> str:
    if file_path:
        if file_path == "-":
            return sys.stdin.read()
        return Path(file_path).read_text(encoding="utf-8")
    return inline or ""


def _print_json(data: Any) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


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

    sub = parser.add_subparsers(dest="command", required=True)

    # init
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
    p_send.add_argument("--from", dest="from_agent", required=True, help="Sender agent ID")
    p_send.add_argument("--to", action="append", required=True, help="Recipients (agent ID, 'all', or '@plan:<id>')")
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

    # reply
    p_reply = sub.add_parser("reply", parents=[common], help="Reply to an existing message")
    p_reply.add_argument("msg_id", help="Message ID (or unique prefix) to reply to")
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

    # inbox
    p_inbox = sub.add_parser("inbox", parents=[common], help="List inbox messages for an agent")
    p_inbox.add_argument("--as", "--agent", dest="agent_id", required=True, help="Agent ID")
    p_inbox.add_argument("--unread", action="store_true", help="Show only unread messages")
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

    # thread
    p_thread = sub.add_parser("thread", parents=[common], help="Read a full message thread")
    p_thread.add_argument("thread_id", help="Thread ID or message ID prefix")
    p_thread.add_argument("--as", "--agent", dest="agent_id", default=None, help="Reader agent ID")
    p_thread.add_argument("--mark-read", action="store_true", help="Mark all thread messages as read")

    # ack
    p_ack = sub.add_parser("ack", parents=[common], help="Acknowledge one or more messages")
    p_ack.add_argument("msg_ids", nargs="+", help="Message IDs (or unique prefixes)")
    p_ack.add_argument("--as", "--agent", dest="agent_id", required=True, help="Agent ID")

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

    # sync
    p_sync = sub.add_parser("sync", parents=[common], help="Sync the mailbox store via git")
    p_sync.add_argument("--remote", default="origin", help="Git remote name (default: origin)")
    p_sync.add_argument("--branch", default=None, help="Git branch name (default: current branch)")
    p_sync.add_argument("--message", "-m", dest="commit_message", default=None, help="Commit message")
    p_sync.add_argument("--pull-only", action="store_true", help="Commit and pull without pushing")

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

    # watch
    from .watch import register_watch_subparsers

    p_watch = sub.add_parser(
        "watch",
        parents=[common],
        help="Mail-triggered multi-agent dispatcher with safety guardrails",
    )
    watch_sub = p_watch.add_subparsers(dest="watch_command", required=True)
    register_watch_subparsers(watch_sub, common)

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
        if msg.get("is_archived"):
            flags.append("archived")
        print(f"State:    {', '.join(flags)}")
    print("-" * 60)
    body = msg.get("body", "")
    if body:
        print(body.rstrip("\n"))


def _dispatch(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    home = getattr(args, "home", None)
    node = getattr(args, "node", None)
    store = MailStore(home=home, node=node)

    cmd = args.command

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
            _print_json(result)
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
            _print_json(reg)
        else:
            print(f"Registered {reg['agent_id']}@{reg['node']} (role={reg['role'] or '-'})")
        return 0

    if cmd == "who":
        peers = store.list_peers(agent_id=args.agent_id)
        if as_json:
            _print_json(peers)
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
                _print_json(plan)
            else:
                print(
                    f"Created plan {plan['id']} [{plan['status']}]: {plan['title']} "
                    f"(participants: {', '.join(plan['participants'])})"
                )
            return 0

        if subcmd == "list":
            plans = store.list_plans(status=args.status)
            if as_json:
                _print_json(plans)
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
                _print_json(plan)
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
                _print_json(upd)
            else:
                print(
                    f"Updated plan {upd['plan_id']} (update={_short_id(upd['id'])}, "
                    f"status={upd['effective_status']}, participants={','.join(upd['effective_participants'])})"
                )
            return 0

    if cmd == "send":
        body = _read_text_arg(args.body, args.body_file)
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
        )
        if as_json:
            _print_json(msg)
        else:
            print(
                f"Sent {msg['id']} [{msg['type']}] {msg['from']} -> {', '.join(msg['to'])}: "
                f"{msg['subject']} (thread={_short_id(msg['thread_id'])})"
            )
        return 0

    if cmd == "reply":
        body = _read_text_arg(args.body, args.body_file)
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
        )
        if as_json:
            _print_json(msg)
        else:
            print(
                f"Replied {msg['id']} -> {msg['reply_to']} [{msg['type']}] "
                f"{msg['from']} -> {', '.join(msg['to'])}: {msg['subject']}"
            )
        return 0

    if cmd == "inbox":
        items = store.list_inbox(
            agent_id=args.agent_id,
            unread_only=args.unread,
            plan_id=args.plan_id,
            msg_type=args.msg_type,
            from_agent=args.from_agent,
            thread_id=args.thread_id,
            limit=args.limit,
            include_sent=args.include_sent,
            include_archived=args.include_archived,
            include_body=args.include_body,
        )
        if as_json:
            _print_json(items)
        else:
            if not items:
                print(f"Inbox empty for {args.agent_id}.")
            else:
                for item in items:
                    unread_mark = "*" if not item.get("is_read", True) else " "
                    ack_mark = "A" if item.get("is_acked") else " "
                    pri = f"!{item['priority']}" if item.get("priority") not in ("normal", None) else ""
                    plan_tag = f" plan={item['plan_id']}" if item.get("plan_id") else ""
                    reply_tag = " [reply?]" if item.get("expects_reply") else ""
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
        )
        if as_json:
            _print_json(msg)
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
            _print_json(thread)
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
        )
        if as_json:
            _print_json(res)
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
            _print_json(res)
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
                _print_json(claim)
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
                _print_json(claims)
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
            return 0

        if subcmd == "release":
            claim = store.release_claim(
                agent_id=args.agent_id,
                claim_id=args.claim_id,
                force=args.force,
            )
            if as_json:
                _print_json(claim)
            else:
                print(f"Released claim {claim['id']} ({claim['repo']}:{','.join(claim['paths'])})")
            return 0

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
            _print_json(res)
        else:
            sha = f" ({res['commit_sha'][:8]})" if res.get("commit_sha") else ""
            print(f"Sync [{res['branch']}]{sha}: {res['summary']}")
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
        )

    if cmd == "watch":
        from .watch import handle_watch_cli

        return handle_watch_cli(args)

    return 1


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    as_json = bool(getattr(args, "json", False))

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
                }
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
