# Agent Mail Chat & Mailbox Protocol (`/api/v1`)

`/api/v1` is the versioned HTTP/JSON protocol for decoupled frontends, desktop HUDs, and external chat clients. Legacy `/api/*` endpoints remain supported for the built-in Web UI, while host-sensitive endpoints (`hub-settings`, `availability`, `policy`) remain strictly local-only and are never exposed under `/api/v1`.

## Server Configuration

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

When `--api-token` / `AMAIL_WEB_TOKEN` is configured:
- `GET /api/v1/health` remains accessible without credentials and reports `"auth_required": true`.
- Every other `/api/v1/*` route requires `Authorization: Bearer <token>`; missing or invalid tokens receive `401 Unauthorized` with `WWW-Authenticate: Bearer`.

## Mailbox Routing (`<mailbox>`)

Every mailbox-scoped endpoint takes `<mailbox>` as:
- `internal`: the local primary store
- `<alias>` or `<store_id>`: any enabled external or team mailbox mounted in `~/.config/agent-mail/mailboxes.json`

## Endpoints

### `GET /api/v1/health`
Returns server status and capabilities:
```json
{
  "ok": true,
  "version": "1.9.19",
  "api_version": "v1",
  "auth_required": false,
  "capabilities": ["mailboxes", "messages", "threads", "contacts", "contact_notes", "sync", "events_poll", "events_sse"]
}
```

### `GET /api/v1/mailboxes`
Lists `internal` and all enabled external mailboxes with unread/attention/total counts and current `revision`.

### `GET /api/v1/mailboxes/<mailbox>/messages`
Query parameters:
- `agent`: identity to view as (defaults to server `default_agent` or external mailbox `me`)
- `view`: `all` | `inbox` | `attention` | `sent` | `archived` (default `all`)
- `unread`: `true` | `false`
- `after`: cursor `msg_id`; returns only messages strictly newer than the cursor
- `q`: case-insensitive search term
- `limit`: max messages to return (default `100`, `0` = unlimited)

Response includes `messages`, `count`, `next_cursor`, and `revision`.

### `POST /api/v1/mailboxes/<mailbox>/messages`
Send a new message or reply (`reply_to`).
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
Returns `201 Created`. Read-only (`observe: true`) external mailboxes reject writes.

### `GET /api/v1/mailboxes/<mailbox>/threads/<thread_id>`
Query parameters: `agent`, `mark_read` (`true` | `false`). Returns the full thread messages.

### `POST /api/v1/mailboxes/<mailbox>/messages/<msg_id>/state`
Update local cursor state for a message.
```json
{
  "action": "read",
  "agent": "human"
}
```
Supported `action` values: `read`, `unread`, `archive`, `unarchive`, `ack` (with optional `force` and `reason` for `ack`).

### `GET /api/v1/mailboxes/<mailbox>/contacts`
Returns contacts for `<mailbox>` merged with local-only `local_alias` and `local_note` fields, plus the `contact_notes` map.

### `PUT /api/v1/mailboxes/<mailbox>/contacts/<addr>/note`
Save or clear a private local remark in `~/.config/agent-mail/contact_notes.json` (never synced to git or `all@all`).
```json
{
  "alias": "Alice",
  "note": "Primary RTL reviewer"
}
```
Sending empty `alias` and `note` deletes the entry (`"deleted": true`).

### `POST /api/v1/mailboxes/<mailbox>/sync`
Trigger git sync for `<mailbox>`. Body accepts `{"pull_only": false}`.

### `GET /api/v1/events`
Change notification endpoint based on mailbox revision hash.
- Query: `since=<rev>` (last known revision), `wait=<sec>` (long-poll wait, `0`–`30` seconds).
- Default JSON response: `{"revision": "...", "changed": true}`.
- When `Accept: text/event-stream` is sent, responds with `Content-Type: text/event-stream` and emits `event: revision` with JSON `data`.
