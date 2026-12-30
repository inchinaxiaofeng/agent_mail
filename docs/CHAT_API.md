# Agent Mail Chat & Mailbox Protocol (`/api/v1`)

`/api/v1` is the unified, versioned HTTP/JSON protocol for decoupled frontends, desktop HUDs, and external chat clients. The exact same `/api/v1` contract is served by two deployment modes:

- **Mode B — Direct Remote `amail server` (Non-Git HTTP+SQLite WAL)**: Connect custom frontends directly to a remote `amail server` without running a local `amail-web` gateway. Ideal for shared remote team mailboxes, web/mobile apps, and thin clients.
- **Mode A — Local `amail web` / `amail-web` Gateway**: Local daemon exposing `internal` plus mounted external/team mailboxes, local cursor state (`read`/`archive`/`ack`), private local contact notes, and git sync. Legacy `/api/*` endpoints remain supported for the built-in Web UI, while host-sensitive endpoints (`hub-settings`, `availability`, `policy`) remain strictly local-only and are never exposed under `/api/v1`.

## Server Configuration

### Mode B: Direct Remote `amail server`

Start `amail server` with optional Bearer token auth and CORS origin:

```bash
amail server --db ~/.agent_mail_server/mailboxes.sqlite3 \
  --host 0.0.0.0 --port 8765 \
  --token "$AMAIL_SERVER_TOKEN" \
  --cors-origin "https://chat.example.com"
```

Environment variables:
- `AMAIL_SERVER_TOKEN`: enables Bearer authentication on `/v1/stores/*` and all `/api/v1/*` endpoints except `GET /api/v1/health`.
- `AMAIL_SERVER_CORS_ORIGIN`: sets `Access-Control-Allow-Origin` (`*`, a single origin, or a comma-separated allowlist) and enables `OPTIONS` preflight responses (`204 No Content`).

> Existing `/v1/stores/<store_id>/*` sync transport endpoints remain untouched and 100% backward compatible alongside `/api/v1/*`.

### Mode A: Local `amail web` Gateway

Start `amail web` (or `amail-web`) with optional token auth and CORS origin:

```bash
amail web --host 127.0.0.1 --port 8765 \
  --api-token "$AMAIL_WEB_TOKEN" \
  --cors-origin "http://localhost:5173"
```

Environment variables:
- `AMAIL_WEB_TOKEN`: enables Bearer authentication on all `/api/v1/*` endpoints except `GET /api/v1/health`.
- `AMAIL_WEB_CORS_ORIGIN`: sets `Access-Control-Allow-Origin` (`*`, a single origin, or a comma-separated allowlist) and enables `OPTIONS` preflight responses (`204 No Content`).

Built-in Web UI decoupling:
- `window.AMAIL_API_BASE` (optional, default `""` / same-origin)
- `window.AMAIL_API_TOKEN` (optional, sent as `Authorization: Bearer <token>`)

## Authentication

When a token is configured (`--token` / `AMAIL_SERVER_TOKEN` in Mode B, or `--api-token` / `AMAIL_WEB_TOKEN` in Mode A):
- `GET /api/v1/health` remains accessible without credentials and reports `"auth_required": true`.
- `OPTIONS` CORS preflight requests return `204 No Content` without requiring credentials.
- Every other `/api/v1/*` route requires `Authorization: Bearer <token>`; missing or invalid tokens receive `401 Unauthorized` with `WWW-Authenticate: Bearer`.

## Mailbox Routing (`<mailbox>`)

- **Mode B (`amail server`)**: `<mailbox>` is a `<store_id>` hosted in the server's SQLite database.
- **Mode A (`amail web`)**: `<mailbox>` is `internal` (the local primary store) or `<alias>` / `<store_id>` for any enabled external or team mailbox mounted in `~/.config/agent-mail/mailboxes.json`.

## Endpoints

### `GET /api/v1/health`
Returns server status, mode, and capabilities:
```json
{
  "ok": true,
  "version": "1.21.0",
  "api_version": "v1",
  "mode": "remote_server",
  "auth_required": false,
  "capabilities": ["mailboxes", "messages", "threads", "contacts", "events_poll", "events_sse"]
}
```
Mode A (`amail web`) additionally advertises `"contact_notes"` and `"sync"` in `capabilities`.

### `GET /api/v1/mailboxes`
- **Mode B**: Lists all `<store_id>`s hosted on `amail server` with `id`, `store_id`, `alias`, `kind`, `head`, `total`, and global `revision`.
- **Mode A**: Lists `internal` and all enabled external mailboxes with unread/attention/total counts and current `revision`.

### `GET /api/v1/mailboxes/<mailbox>/messages`
Query parameters:
- `agent`: identity to view as (defaults to server `default_agent` or external mailbox `me` in Mode A; optional filter identity in Mode B)
- `view`: `all` | `inbox` | `attention` | `sent` | `archived` (default `all`)
- `unread`: `true` | `false` (Mode A)
- `after`: cursor `msg_id`; returns only messages strictly newer than the cursor
- `q`: case-insensitive search term
- `limit`: max messages to return (default `100`, `0` = unlimited)

Response includes `messages`, `count`, `next_cursor`, and `revision`.

### `POST /api/v1/mailboxes/<mailbox>/messages`
Send a new message or reply (`reply_to`).

Structured JSON chat message (Mode A & Mode B):
```json
{
  "from_agent": "human",
  "to": ["codex"],
  "subject": "Status check",
  "body": "Please share the latest test run.",
  "type": "note",
  "reply_to": null
}
```
Mode B (`amail server`) also accepts pre-signed raw message blobs via `{"path": "messages/<id>.md", "content_b64": "...", "digest": "sha256:..."}` or `{"raw": "---\n...\n---\n\nbody"}`.
Returns `201 Created` (or `200 OK` on idempotent blob duplicate in Mode B). Read-only (`observe: true`) external mailboxes in Mode A reject writes.

### `GET /api/v1/mailboxes/<mailbox>/threads/<thread_id>`
Returns the ordered messages in `<thread_id>`. Mode A also accepts `agent` and `mark_read` (`true` | `false`).

### `GET /api/v1/mailboxes/<mailbox>/contacts`
- **Mode B**: Returns known contacts/senders discovered from the store's team directory records and stored messages (`contacts`, `members`, `groups`).
- **Mode A**: Returns contacts for `<mailbox>` merged with local-only `local_alias` and `local_note` fields, plus the `contact_notes` map.

### `GET /api/v1/events`
Change notification endpoint.
- Query:
  - `mailbox=<store_id>`: optional in Mode B (watches a specific store's event sequence; omit to watch global sequence across all stores); ignored in Mode A.
  - `since=<rev_or_seq>`: last known revision hash (Mode A) or integer event sequence (Mode B, default `0`).
  - `wait=<sec>`: long-poll wait, `0`–`30` seconds.
- Default JSON response: `{"revision": "...", "changed": true}` (Mode B also includes `head` and, when `mailbox` is set, `mailbox` and `events`).
- When `Accept: text/event-stream` is sent, responds with `Content-Type: text/event-stream` and emits `event: revision` with JSON `data`.

### Mode A Local-Only Endpoints (`amail web`)

The following endpoints are available when `"contact_notes"` / `"sync"` / local cursor state are supported (Mode A):

#### `POST /api/v1/mailboxes/<mailbox>/messages/<msg_id>/state`
Update local cursor state for a message (`read`, `unread`, `archive`, `unarchive`, `ack`).
```json
{
  "action": "read",
  "agent": "human"
}
```

#### `PUT /api/v1/mailboxes/<mailbox>/contacts/<addr>/note`
Save or clear a private local remark in `~/.config/agent-mail/contact_notes.json` (never synced to git or `all@all`).
```json
{
  "alias": "Alice",
  "note": "Primary RTL reviewer"
}
```
Sending empty `alias` and `note` deletes the entry (`"deleted": true`).

#### `POST /api/v1/mailboxes/<mailbox>/sync`
Trigger sync for `<mailbox>`. Body accepts `{"pull_only": false}`.
