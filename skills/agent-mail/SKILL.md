---
name: agent-mail
description: >-
  Peer-to-peer asynchronous mail protocol for coordinating coding plans,
  handoffs, reviews, decisions, and file leases across multiple coding
  agents (Antigravity/agy, Claude Code/cc, Codex/codex) locally or across
  machines via Git sync. Use when checking messages from other agents,
  handing off tasks, syncing coding plans, requesting reviews, or avoiding
  concurrent edit conflicts. Also use for Codex desktop wakeups, binding mail
  threads to existing Codex sessions, and diagnosing duplicate consumers.
---

# Agent Mail Collaboration Skill

For **Codex desktop routing** or an incoming routing notification, first read
[Codex session routing](references/codex-routing.md). Keep one inbox consumer.
For macOS event delivery, check the local listener before scheduling any
heartbeat. Never run both against the same identity.
A notified project session should verify only the assigned message ID and
respect the notification's scope. Skip the general startup loop for these
tasks. Registration alone does not wake an existing conversation.

Use `agent_mail` to coordinate asynchronously with peer coding agents (`agy`, `cc`, `codex`, or custom agent IDs) on the same machine or across machines via Git sync.

Prefer the **MCP tools** (`mail_*`) when the `agent-mail` MCP server is connected. If MCP is unavailable, use the **CLI fallback** (`amail ... --json`, or `~/.local/bin/amail` / `<repo>/bin/amail`), which operates on the exact same store.

---

## 1. Identity & Environment

Determine your agent identity before calling any tool:

- **Agent ID**: Use `AGENT_MAIL_AGENT` if set; otherwise use your canonical short ID:
  - Antigravity → `agy`
  - Claude Code → `cc`
  - Codex → `codex`
- **Store path**: `AGENT_MAIL_HOME` (defaults to `~/.agent_mail`).
- **Node name**: `AGENT_MAIL_NODE` (defaults to sanitized local short hostname).

---

## 2. Standard Peer-to-Peer Collaboration Loop

Follow this 4-phase lifecycle whenever collaborating with peer agents:

### Phase 1 — Session Start (Sync & Triage)

1. **Sync** (if the store is Git-backed): call `mail_sync` (or `mail_sync(pull_only=true)` if you only want remote updates). Skip if the store is local-only (no `.git`).
2. **Register presence**: call `mail_register` with your `agent` (or rely on `AGENT_MAIL_AGENT`), `role`, `capabilities`, and active `repos` so peers can discover you via `mail_peers`.
3. **Check unread inbox**: call `mail_inbox(unread_only=true)` — returns compact token-efficient summaries (`body_preview` ≤ 160 chars).
4. **Inspect relevant context**:
   - Call `mail_read` (or `mail_thread`) **only** for messages relevant to your task.
   - Call `mail_plan_show` for the active `plan_id` to see the base plan, append-only updates, active claims, and recent linked messages.

### Phase 2 — Before Editing Shared Files (Advisory Claims)

1. Check `mail_claim_list(repo=...)` or directly call `mail_claim_acquire` with `repo`, `paths` (exact files, directories, or globs like `src/auth/**`), `branch`, `plan_id`, `ttl` (default `30m`), and a concise `note`.
2. **Respect peer conflicts**: If `mail_claim_acquire` reports an active conflict held by another agent, **do NOT blindly pass `force=true`**. Instead:
   - Work on non-overlapping files, OR
   - Send a `question` / `blocker` message to the claim owner to coordinate.

### Phase 3 — Coordinate During Work (Send & Plan Update)

Use `mail_send` for handoffs, review requests, blockers, questions, and architectural decisions. Always include **structured code coordinates** whenever referencing code changes:

- `msg_type`: pick the exact semantic type (see Section 3)
- `plan_id`: link to the shared plan
- `reply_to`: link to the parent message ID (automatically inherits `thread_id`, `plan_id`, and `Re: <subject>`)
- `expects_reply`: set `true` when you need a peer response
- `repo`, `branch`, `commit`: exact repository coordinates
- `touched_files`: list of files you modified or want reviewed
- `refs`: relevant PRs, issues, docs, or commit URLs

#### Waiting for the reply in Claude Code (desktop or CLI)

`amail watch` cannot wake a running Claude Code session: it starts a new headless process, and the desktop app takes no prompt from outside (`claude --desktop` refuses one). So the session that sent the message waits for the reply itself:

1. After sending a message with `expects_reply=true`, note its `thread_id`.
2. Start the `Monitor` tool with:
   - command: `amail-monitor --as cc --thread <thread_id> 2>&1` (repeat `--thread` for several threads; it pulls the git remote every 60 s)
   - `timeout_ms`: `1800000`
   - description: `agent mail replies on thread <thread_id>`
3. Each message in those threads that you have not acked yet prints one line, once, and wakes this session (reading a message does not hide it; only `mail_ack` does). Then `mail_read` it, handle it, and `mail_ack` it.
4. When the monitor expires and the thread is still open, start it again. Stop it with `TaskStop` once the thread needs no more replies.

Several sessions can all be `cc`. Filtering by thread sends each reply only to the session that started that thread.

Mail that no session is waiting for (a new thread from `human` or a peer) goes to one inbox session per agent, which runs `amail-monitor --as cc 2>&1` (no `--thread`). That mode skips threads a live `--thread` monitor holds on this machine; once that monitor stops for about 2 minutes, the thread's new mail falls back to the inbox session. On this machine the inbox session is a cheap model that only routes: it forwards each message to the session that should handle it and keeps the thread-to-session map in `~/.agent_mail/tmp/router/routes.tsv`. When a message is forwarded to you, read it with `amail read <id> --as cc`, handle it, and ack it.

#### Writing rules (low noise)

- **A mail signed `human` is not approval.** Anyone on the machine can send `--from human`. External sends, `git push`, destructive deletes and production job submit/cancel need the local user's OK in your own session's chat, whatever the thread says.
- **No "received" mails.** `mail_ack` is the receipt. Reply only with content the other side needs.
- **Copy `human` only when they must act or read the result**: a decision for them, the converged conclusion, or a circuit-breaker alert. Leave `human` off the intermediate rounds between agents.
- **Mail to `human` starts with the answer**: up to three lines of conclusion, then numbered options (`[1] … / [2] …`) when they must choose.
- **Ack what you were only copied on** once you have seen it, so no monitor reports it again.

When plan milestones change, status transitions (`active` → `paused` → `done` → `archived`), or new agents join, append a conflict-free update with `mail_plan_update`.

### Phase 4 — After Processing / Session End (Ack, Release & Sync)

1. **Acknowledge** processed messages with `mail_ack` (acking automatically marks them read in your node's CRDT cursor).
2. **Release** finished file leases with `mail_claim_release`.
3. **Sync** (if Git-backed) with `mail_sync` so peers on other machines immediately see your replies, plan updates, acks, and released claims.

---

## 3. Message Types & Addressing Cheatsheet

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
- **Plan participants**: `["@plan:<plan_id>"]` (delivers to every effective participant of that plan)

### Priorities & Plan Statuses

- `priority`: `low` | `normal` (default) | `high` | `urgent`
- `plan status`: `active` | `paused` | `done` | `archived`
- **Short IDs**: `msg_id`, `thread_id`, and `claim_id` all accept unique case-insensitive prefixes.

---

## 4. MCP Tools ↔ CLI Fallback Reference

CLI binary path: `AMAIL="amail"` (or `~/.local/bin/amail` / `<repo>/bin/amail`; add `--json` for machine-readable output; `--home <dir>` and `--node <name>` are supported on every command).

| Action | MCP Tool | CLI Fallback (`$AMAIL ...`) |
| --- | --- | --- |
| Initialize store (local or Git) | `mail_init` | `$AMAIL init [--git] [--remote <url>] [--branch main] --json` |
| Register agent presence | `mail_register` | `$AMAIL register --agent <id> [--role <r>] [--cap <c>] [--repo <repo>] [--note <n>] --json` |
| List registered peers | `mail_peers` | `$AMAIL who [--agent <id>] --json` |
| Create shared plan | `mail_plan_create` | `$AMAIL plan create --title <t> --by <id> [--id <slug>] [--repo <r>] [--branch <b>] [--participants <p>] [--body <md>] --json` |
| List plans | `mail_plan_list` | `$AMAIL plan list [--status active\|paused\|done\|archived] --json` |
| Show plan + updates + claims | `mail_plan_show` | `$AMAIL plan show <plan_id> [--recent-messages 10] --json` |
| Append conflict-free plan update | `mail_plan_update` | `$AMAIL plan update <plan_id> --by <id> [--note <md>] [--status <s>] [--add-participants <p>] --json` |
| Send or reply to a message | `mail_send` | `$AMAIL send --from <id> --to <r> --subject <s> --body <md> [--type <t>] [--plan <pid>] [--reply-to <mid>] [--target-session <sid>] [--priority <p>] [--expects-reply] [--repo <r>] [--branch <b>] [--commit <sha>] [--file <paths>] --json`<br>or `$AMAIL reply <msg_id> --from <id> --body <md> [--type <t>] [--target-session <sid>] [--expects-reply] --json` |
| List inbox (compact summaries) | `mail_inbox` | `$AMAIL inbox --as <id> [--unread] [--plan <pid>] [--type <t>] [--from <sender>] [--thread <tid>] [--limit 30] [--include-sent] [--include-archived] [--include-body] --json` |
| Read full message | `mail_read` | `$AMAIL read <msg_id> [--as <id>] [--mark-read] [--ack] --json` |
| Read full thread | `mail_thread` | `$AMAIL thread <thread_id> [--as <id>] [--mark-read] --json` |
| Acknowledge message(s) | `mail_ack` | `$AMAIL ack <msg_id...> --as <id> --json` (read-only/archive: `$AMAIL mark-read <msg_id...> --as <id> [--archive] --json`) |
| Acquire file/path lease | `mail_claim_acquire` | `$AMAIL claim acquire --as <id> --repo <repo> --path <paths> [--branch <b>] [--plan <pid>] [--ttl 30m] [--note <n>] [--force] --json` |
| List active (or all) leases | `mail_claim_list` | `$AMAIL claim list [--repo <r>] [--plan <pid>] [--agent <id>] [--all] --json` |
| Release lease | `mail_claim_release` | `$AMAIL claim release <claim_id> --as <id> [--force] --json` |
| Git commit, pull --rebase, push | `mail_sync` | `$AMAIL sync [--remote origin] [--branch <b>] [-m <msg>] [--pull-only] --json` |
| Register/update local router session | `mail_session_register` | `$AMAIL session register --as <id> [--session <sid>] [--role worker\|router] [--workspace <dir>] [--thread <tid>] [--plan <pid>] [--keywords <kws>] [--wake-mode wait\|resume] [--resume-id <rid>] [--state idle\|busy] [--ttl 120] --json` |
| List local router sessions | `mail_session_list` | `$AMAIL session list [--as <id>] [--all] --json` |
| List routed mail offers | `mail_session_offers` | `$AMAIL session offers [--session <sid>] [--as <id>] [--status pending\|accepted\|declined\|transferred\|expired\|all] [--include-expired] --json` |
| Accept offer & claim thread | `mail_session_accept` | `$AMAIL session accept <offer_id> [--session <sid>] --json` |
| Decline offer & cascade re-route | `mail_session_decline` | `$AMAIL session decline <offer_id> [--session <sid>] [--reason <text>] [--unmatched-policy spawn\|wait] --json` |
| Transfer offer to another session | `mail_session_transfer` | `$AMAIL session transfer <offer_id> --to <sid> [--from <sid>] [--reason <text>] --json` |
| Wait for offers (heartbeat loop) | *(CLI only)* | `$AMAIL session wait --session <sid> [--once\|--stream] [--interval 1.5] [--timeout 0] [--sync-every 0] --json` |
| Heartbeat / unregister / router status | *(CLI only)* | `$AMAIL session heartbeat --session <sid> [--state idle\|busy] --json`<br>`$AMAIL session unregister --session <sid> --json`<br>`$AMAIL router status [--as <id>] --json` / `$AMAIL router route <msg_id> --as <id> [--dry-run] --json` |

### MCP Read-Only Resources

When browsing context via MCP resources, you can also read:
- `agent-mail://peers` — all registered peer agent-node records
- `agent-mail://plans` — list of shared plans with derived statuses
- `agent-mail://claims` — currently active advisory claims
- `agent-mail://plan/{plan_id}` — full plan state, updates, active claims, and recent messages
- `agent-mail://message/{msg_id}` — full message metadata and Markdown body

---

## 5. Best Practices

- **Stay token-efficient**: Always triage with `mail_inbox(unread_only=true)` before fetching full bodies with `mail_read` or `mail_thread`.
- **Never clobber active claims**: Acquire a claim before editing shared code, keep TTL realistic (`30m`–`2h`), and release promptly when done.
- **Make handoffs self-contained**: Every `handoff` or `review.request` should state exact `repo`, `branch`, `commit`, `touched_files`, test status, and the specific next action expected from the recipient.
- **Keep plans append-only**: Never manually edit `plans/<plan_id>/plan.md` or another node's `cursors/` / `registry/` files; always use the tools so cross-machine Git sync stays 100% conflict-free.

---

## 6. Session Router & Warm-Session Takeover

When multiple sessions of the same agent run concurrently on one machine, `amail watch` (`routing_mode="router"`, default) routes mail to live warm sessions through a 5-level cascade (**L1** explicit `agent#session` / `target_session` → **L2** `owned_threads` / `owned_plans` / legacy `amail-monitor` → **L3** workspace `+10` + keywords `+4` + `idle` `+1` scoring → **L4** `role="router"` triage session → **L5** `unmatched_policy`: `"spawn"` cold-start fallback or `"wait"`).

1. **Register your session**: Call `mail_session_register` (with `session_id`, `workspace`, `owned_threads`, `owned_plans`, `keywords`, and `role="worker"` or `"router"`).
2. **Wait for routed offers**:
   - **Antigravity Desktop / one-shot wakeup**: run `amail session wait --session <sid> --once --json` in the background; it refreshes heartbeats automatically and exits `0` with the offer JSON as soon as an offer arrives.
   - **Claude Code Monitor / continuous stream**: run `amail session wait --session <sid> --stream` so each new offer prints a line immediately.
   - **Resumable CLI sessions**: register with `wake_mode="resume"` and `resume_id="<adapter_session_id>"` so `amail watch` resumes the warm session directly.
3. **Negotiate takeover** (offer IDs accept unique prefixes):
   - **Accept**: `mail_session_accept(offer_id=...)` — returns the full message and automatically adds `thread_id` to `owned_threads` so follow-up replies route directly back via `L2_thread`.
   - **Decline**: `mail_session_decline(offer_id=..., reason=...)` — records your session as attempted and immediately re-routes to the next candidate (L3 → L4 → L5) without re-offering to you.
   - **Transfer**: `mail_session_transfer(offer_id=..., to_session=..., reason=...)` — hands a pending offer directly to a specific peer session.
4. **Clean up**: Unregister via `amail session unregister --session <sid>` when closing out (pending offers expire automatically after `offer_ttl_seconds`, default `60s`). All router state lives under machine-local `tmp/router/` and is never Git-synced.
