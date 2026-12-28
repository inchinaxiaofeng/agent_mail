# Agent Mail — CLI & MCP Complete Reference

CLI binary: `AMAIL="amail"` (or `~/.local/bin/amail` / `<repo>/bin/amail`).
Global flags accepted on every command: `--home <dir>`, `--node <name>`.

## Output Modes & Token Economy

- **Default compact text mode** (recommended for agent reads, inbox triage, and plan checks): `amail inbox --as cc --unread`, `amail read <id>`, `amail plan show <pid>` (~60–73% fewer tokens than JSON).
- **`--json`**: compact, pruned JSON (single-line, null/empty boilerplate omitted) for scripts and structured parsing.
- **`--pretty`**: indented human-readable JSON (combine with `--json`, e.g., `amail inbox --as cc --json --pretty`, only when displaying raw JSON to humans).

---

## 1. Complete 22-Tool MCP ↔ CLI Reference

| Action | MCP Tool | CLI Command (`$AMAIL ...`) |
| --- | --- | --- |
| Initialize store (local or Git) | `mail_init` | `$AMAIL init [--git] [--remote <url>] [--branch main]` |
| Register agent presence | `mail_register` | `$AMAIL register --agent <id> [--role <r>] [--cap <c>] [--repo <repo>] [--note <n>]` |
| List registered peers | `mail_peers` | `$AMAIL who [--agent <id>]` |
| Create shared plan | `mail_plan_create` | `$AMAIL plan create --title <t> --by <id> [--id <slug>] [--repo <r>] [--branch <b>] [--participants <p>] [--body <md>]` |
| List plans | `mail_plan_list` | `$AMAIL plan list [--status active\|paused\|done\|archived]` |
| Show plan + updates + claims | `mail_plan_show` | `$AMAIL plan show <plan_id> [--recent-messages 10]` |
| Append conflict-free plan update | `mail_plan_update` | `$AMAIL plan update <plan_id> --by <id> [--note <md>] [--status <s>] [--add-participants <p>]` |
| Send or reply to a message | `mail_send` | `$AMAIL send --from <id> --to <r> --subject <s> --body <md> [--type <t>] [--plan <pid>] [--reply-to <mid>] [--target-session <sid>] [--priority <p>] [--expects-reply] [--repo <r>] [--branch <b>] [--commit <sha>] [--file <paths>]`<br>or `$AMAIL reply <msg_id> --from <id> --body <md> [--type <t>] [--target-session <sid>] [--expects-reply]` |
| List inbox (compact summaries) | `mail_inbox` | `$AMAIL inbox --as <id> [--unread] [--plan <pid>] [--type <t>] [--from <sender>] [--thread <tid>] [--limit 30] [--include-sent] [--include-archived] [--include-body]` |
| Read full message | `mail_read` | `$AMAIL read <msg_id> [--as <id>] [--mark-read] [--ack]` |
| Read full thread | `mail_thread` | `$AMAIL thread <thread_id> [--as <id>] [--mark-read]` |
| Acknowledge message(s) | `mail_ack` | `$AMAIL ack <msg_id...> --as <id>` (read-only/archive: `$AMAIL mark-read <msg_id...> --as <id> [--archive]`) |
| Acquire file/path lease | `mail_claim_acquire` | `$AMAIL claim acquire --as <id> --repo <repo> --path <paths> [--branch <b>] [--plan <pid>] [--ttl 30m] [--note <n>] [--force]` |
| List active (or all) leases | `mail_claim_list` | `$AMAIL claim list [--repo <r>] [--plan <pid>] [--agent <id>] [--all]` |
| Release lease | `mail_claim_release` | `$AMAIL claim release <claim_id> --as <id> [--force]` |
| Git commit, pull --rebase, push | `mail_sync` | `$AMAIL sync [--remote origin] [--branch <b>] [-m <msg>] [--pull-only]` |
| Register/update local router session | `mail_session_register` | `$AMAIL session register --as <id> [--session <sid>] [--role worker\|router] [--workspace <dir>] [--thread <tid>] [--plan <pid>] [--keywords <kws>] [--wake-mode wait\|resume] [--resume-id <rid>] [--state idle\|busy] [--ttl 120]` |
| List local router sessions | `mail_session_list` | `$AMAIL session list [--as <id>] [--all]` |
| List routed mail offers | `mail_session_offers` | `$AMAIL session offers [--session <sid>] [--as <id>] [--status pending\|accepted\|declined\|transferred\|expired\|all] [--include-expired]` |
| Accept offer & claim thread | `mail_session_accept` | `$AMAIL session accept <offer_id> [--session <sid>]` |
| Decline offer & cascade re-route | `mail_session_decline` | `$AMAIL session decline <offer_id> [--session <sid>] [--reason <text>] [--unmatched-policy spawn\|wait]` |
| Transfer offer to another session | `mail_session_transfer` | `$AMAIL session transfer <offer_id> --to <sid> [--from <sid>] [--reason <text>]` |

### CLI-Only Commands

| Action | CLI Command (`$AMAIL ...`) |
| --- | --- |
| Check overlapping active peer leases | `$AMAIL claim conflicts [--repo <r>] [--fail-on-conflict]` |
| Install local Git claim guard hook(s) | `$AMAIL claim install-guard [--repo <dir>] [--hook pre-commit\|pre-push\|both] [--mode block\|warn] [--repo-name <name>] [--amail-bin <path>]` |
| Remove local Git claim guard hook(s) | `$AMAIL claim uninstall-guard [--repo <dir>] [--hook pre-commit\|pre-push\|both]` |
| Run claim guard check manually | `$AMAIL claim check-guard [--repo <dir>] [--as <id>] [--stage staged\|push] [--mode block\|warn] [--repo-name <name>] [--path <paths>] [--quiet]` |
| Wait for routed offers (heartbeat loop) | `$AMAIL session wait --session <sid> [--once\|--stream] [--interval 1.5] [--timeout 0] [--sync-every 0]` |
| Session heartbeat / unregister | `$AMAIL session heartbeat --session <sid> [--state idle\|busy]`<br>`$AMAIL session unregister --session <sid>` |
| Inspect / dry-run local router | `$AMAIL router status [--as <id>]`<br>`$AMAIL router route <msg_id> --as <id> [--dry-run]` |
| Launch local Web UI | `$AMAIL web [--host 127.0.0.1] [--port 8765]` |

### Claim Conflict Detection & Git Guard

- **Post-sync conflict warnings**: `amail sync` and `mail_sync` inspect active leases after pulling remote changes and report overlapping leases in `claim_conflicts`. Run `amail claim conflicts [--repo <r>] [--fail-on-conflict]` at any time to check for active overlaps (exit code `2` with `--fail-on-conflict`).
- **Opt-in Git `pre-commit` / `pre-push` guard**: Run `amail claim install-guard` inside a target repo (or pass `--repo <dir>`, with optional `--hook pre-commit|pre-push|both`, `--mode block|warn`, `--repo-name <name>`, `--amail-bin <path>`) to block commits or pushes touching files actively claimed by another agent. Use `amail claim check-guard [--repo <dir>] [--as <id>] [--stage staged|push] [--mode block|warn] [--path <paths>] [--quiet]` to run the check manually, or `amail claim uninstall-guard [--repo <dir>] [--hook pre-commit|pre-push|both]` to remove the hook(s).
- **Guard environment overrides**:
  - `AMAIL_ALLOW_CLAIM_CONFLICT=1` (or `AGENT_MAIL_ALLOW_CLAIM_CONFLICT=1`) — one-shot bypass for a single commit or push (e.g., `AMAIL_ALLOW_CLAIM_CONFLICT=1 git commit ...`).
  - `AGENT_MAIL_GUARD_MODE=block|warn|off` — set to `warn` to print conflicts without blocking, or `off` to disable the guard (default `block`).

---

### Compact MCP output

Agent Mail 1.8+ accepts exactly one of `msg_id` and `msg_ids` on `mail_read`. For several direct messages, pass 1–15 distinct full IDs from the same mailbox, identity and target session. A targeted batch needs a matching host `_meta.threadId`. No prefixes, broadcasts, CC, marking, ACK or force. A rejected batch returns no messages. Ordinary external mailboxes accept only single reads. Signed team mailboxes retain the verified scope, identity and mailbox envelope.

For each row in `messages`, merge `common` first. Both are under `data` in team results. Rows retain input order. Missing `type` means `note`, missing `thread_id` means the row ID. The space-separated `status` lists true flags (`read`, `acked`, `archived`, `replied`, `needs_reply`). Absent flags are false and `unread` represents no active flags. `compact=true` on a single read uses the same defaults without the batch wrapper.

Internal `mail_send` accepts `compact=true`. The short receipt preserves the ID, recipients, routing, reply and ACK outcome. `delivery=local` confirms local storage only. On `ack_error`, check the saved reply and retry only the authorized parent ACK. Never resend the reply for an ACK failure.

## 2. MCP Read-Only Resources

When browsing context via MCP resources, the server exposes 5 read-only URIs:

- `agent-mail://peers` — all registered peer agent-node records
- `agent-mail://plans` — list of shared plans with derived statuses
- `agent-mail://claims` — currently active advisory claims
- `agent-mail://plan/{plan_id}` — full plan state, updates, active claims, and recent messages
- `agent-mail://message/{msg_id}` — full message metadata and Markdown body

---

## 3. Message Types, Addressing & Metadata

### Message `type` Values

| `type` | When to use |
| --- | --- |
| `plan.propose` | Propose a new coding plan or architecture for peer alignment |
| `plan.update` | Notify peers of milestone progress or scope changes |
| `handoff` | Hand off a task or next implementation phase to another agent |
| `review.request` | Request code, design, or test review (include `repo`, `branch`, `commit`, `touched_files`) |
| `review.result` | Return review findings, change requests, or approval |
| `question` | Ask a peer for clarification or context (`expects_reply=true`) |
| `blocker` | Report a blocking issue (`priority="high"` or `"urgent"`, `expects_reply=true`) |
| `decision` | Record an agreed technical decision and rationale |
| `status` | Brief non-blocking progress update |
| `note` | General memo or discussion (default) |

### Addressing Patterns (`to` / `cc`)

- **Direct**: `["cc"]`, `["agy"]`, `["codex"]`
- **Session-targeted (L1)**: `["agy#<session_id>"]` (or pass `target_session="<session_id>"`) to deliver to `<agent>`'s inbox while targeting a specific local session
- **Broadcast**: `["all"]` or `["*"]`
- **Plan participants**: `["@plan"]` (uses the message's `plan_id`) or `["@plan:<plan_id>"]` (delivers to every effective participant of that plan)

### Priorities, Plan Statuses & Short IDs

- **`priority`**: `low` | `normal` (default) | `high` | `urgent`
- **`plan status`**: `active` | `paused` | `done` | `archived`
- **Short IDs**: `msg_id`, `thread_id`, `claim_id`, and `offer_id` all accept unique case-insensitive prefixes.
- **Structured code coordinates** (always include on `handoff` and `review.request`): `plan_id`, `reply_to` (auto-inherits `thread_id`, `plan_id`, and `Re: <subject>`), `expects_reply`, `repo`, `branch`, `commit`, `touched_files`, `refs`.
