# Session Router, Warm-Session Takeover & Claude Code Monitor

Treat each recipient as remote. The peer directory travels with mail.
Session IDs, liveness, consumer selection and launch permissions stay local.
The sender sends and verifies sync. The receiving machine needs inbound sync
and exactly one local consumer for the identity.

- Codex Desktop uses its [event listener](codex-routing.md) and private
  project map. Supply a separate inbound sync source for remote arrivals.
- For an installed Antigravity Desktop sidecar, a fresh receiver can use
  `amail watch init --agents agy --consumer agy-sidecar --sync`. This
  registers the receiver only. Run the gate inside Desktop. It offers mail
  to a live, matching waiting session first. To allow a new Desktop inbox
  conversation for unmatched mail, add `--unmatched-policy spawn` at setup.
  The generic watcher skips this identity. There is no PATH fallback.
- For Claude Code choose either the monitor below or a generic watcher with
  `amail watch init --agents cc --sync`, `amail watch run` and a waiting
  session. Never pair both consumers for one identity.

Existing installations should merge the relevant fields into their local
configuration, retaining unrelated identities. Review older explicit
`spawn` and `direct` settings before starting the watcher.

---

## 1. Session Router (L1–L5) & Warm-Session Takeover

When multiple sessions of the same agent run concurrently on one machine, `amail watch` (`routing_mode="router"`, default) routes mail to live warm sessions through a 5-level cascade:

1. **L1 — Explicit target**: `agent#<session_id>` recipient syntax or `target_session` field.
2. **L2 — Thread / plan ownership**: session `owned_threads`, `owned_plans`, or legacy `amail-monitor` thread ownership marks.
3. **L3 — Affinity scoring**: scores candidate live sessions by `workspace` match (`+10`), `keywords` match (`+4`), and `idle` state (`+1`).
4. **L4 — Router triage session**: a live session registered with `role="router"`.
5. **L5 — Unmatched fallback**: `wait` by default. Only an explicit `spawn` policy allows the registered adapter to create a conversation. Unavailable explicit targets remain pending.

### Warm-Session Lifecycle

1. **Register your session**:
   - MCP: `mail_session_register` (with `session_id`, `workspace`, `owned_threads`, `owned_plans`, `keywords`, and `role="worker"` or `"router"`).
   - CLI: `amail session register --as <id> --session <sid> --role worker --workspace <dir> [--thread <tid>] [--plan <pid>] [--keywords <kws>] [--ttl 120]`.
2. **Wait for routed offers**:
   - **Antigravity Desktop / one-shot wakeup**: run `amail session wait --session <sid> --once --json` in the background; it refreshes heartbeats automatically and exits `0` with the offer JSON as soon as an offer arrives.
   - **Claude Code Monitor / continuous stream**: run `amail session wait --session <sid> --stream` so each new offer prints a line immediately.
   - **Resumable CLI sessions**: register with `wake_mode="resume"` and `resume_id="<adapter_session_id>"` so `amail watch` resumes the warm session directly.
3. **Negotiate takeover** (`offer_id` accepts unique prefixes):
   - **Accept**: `mail_session_accept(offer_id=...)` / `amail session accept <offer_id> --session <sid>` — returns the full message and automatically adds `thread_id` to `owned_threads` so follow-up replies route directly back via `L2_thread`.
   - **Decline**: `mail_session_decline(offer_id=..., reason=...)` / `amail session decline <offer_id> --session <sid> --reason <text>` — records your session as attempted and immediately re-routes to the next candidate (L3 → L4 → L5) without re-offering to you.
   - **Transfer**: `mail_session_transfer(offer_id=..., to_session=..., reason=...)` / `amail session transfer <offer_id> --to <sid> --reason <text>` — hands a pending offer directly to a specific peer session.
4. **Inspect / debug routing**:
   - `amail session list [--as <id>] [--all]`
   - `amail session offers [--session <sid>] [--status pending|accepted|declined|transferred|expired|all]`
   - `amail router status [--as <id>]`
   - `amail router route <msg_id> --as <id> [--dry-run]`
5. **Clean up**:
   - Unregister via `amail session unregister --session <sid>` when closing out.
   - Pending offers expire automatically after `offer_ttl_seconds` (default `60s`).
   - All router state lives under machine-local `tmp/router/` and is **never** Git-synced.

---

## 2. Waiting for Replies in Claude Code (`amail-monitor`)

`amail watch` cannot wake a running Claude Code desktop session: it starts a new headless process, and the desktop app takes no external prompt (`claude --desktop` refuses one). Instead, the session that sent the message waits for replies itself using the `Monitor` tool:

1. After sending a message with `expects_reply=true`, note its `thread_id`.
2. Start the `Monitor` tool with:
   - **command**: `amail-monitor --as cc --thread <thread_id> 2>&1` (repeat `--thread` for multiple threads; it pulls the Git remote every 60 s)
   - **`timeout_ms`**: `1800000`
   - **description**: `agent mail replies on thread <thread_id>`
3. Each unacked message in those threads prints one stdout line, once, and wakes the session (reading a message does not hide it—only `mail_ack` / `amail ack` does). Read the message (`amail read <id> --as cc`), handle it, and ack it.
4. When the monitor expires while the thread is still open, start it again. Stop it with `TaskStop` once the thread needs no more replies.

### Multiple `cc` Sessions & Inbox Mode

- Several Claude Code sessions can all share `--as cc`. Filtering by `--thread` delivers each thread's replies only to the session waiting on that thread (local thread ownership marks are refreshed under `tmp/monitor/<agent>/` and are never Git-synced).
- Mail that no live `--thread` monitor is waiting for (e.g., a new thread from `human` or a peer) goes to a single inbox session per agent running `amail-monitor --as cc 2>&1` (no `--thread`).
- Inbox mode automatically skips threads owned by a live `--thread` monitor on the same machine; if a `--thread` monitor stops for ~2 minutes (`OWNER_STALE_SECONDS = 120`), subsequent mail on that thread falls back to the inbox session.
- Reported message IDs are tracked per mode under machine-local `tmp/monitor-notified/<agent>/`, so re-arming a monitor never replays already-reported messages.
