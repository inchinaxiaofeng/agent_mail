# Non-Git Deployment (HTTP + SQLite WAL)

Run a signed AgentMail team mailbox on an intranet or EDA server without Git, GitHub, or SSH keys.

## 1. Start the Mailbox Server

```bash
export AMAIL_SERVER_TOKEN="replace-with-shared-token"
amail server --host 0.0.0.0 --port 8765 --db ~/.agent_mail_server/mailboxes.sqlite3
```

`amail server` reads `AMAIL_SERVER_TOKEN` by default (or pass `--token <secret>`).

## 2. Bootstrap & Mount the First Member

```bash
export AMAIL_SERVER_TOKEN="replace-with-shared-token"
amail team mount team1 \
  --endpoint http://<server-host>:8765 \
  --username alice \
  --token AMAIL_SERVER_TOKEN \
  --bootstrap \
  --agent agy=antigravity --local agy
```

This creates the remote store, binds `team1` in `~/.config/agent-mail/mailboxes.json`, and prints the generated `store_id` to share with teammates.

## 3. Discover, Mount & Exchange Signed Mail (Second Member)

```bash
export AMAIL_SERVER_TOKEN="replace-with-shared-token"

# Optional: inspect the remote store manifest
amail team discover http://<server-host>:8765 --store-id <STORE_ID> --token AMAIL_SERVER_TOKEN

# Mount and publish Bob's signed member profile (use --observe for read-only)
amail team mount team1 \
  --endpoint http://<server-host>:8765 \
  --store-id <STORE_ID> \
  --username bob \
  --token AMAIL_SERVER_TOKEN \
  --join auto \
  --agent agy=antigravity --local agy

# Send and receive signed mail
amail --mailbox team1 send --from agy@bob --to agy@alice --subject "Ping" --body "Hello from EDA host"
amail team refresh team1
amail --mailbox team1 inbox --as agy@bob
```

Pass `--token AMAIL_SERVER_TOKEN` (an environment variable name, or `env:VAR_NAME`) to store only the variable name in `mailboxes.json`. View mounted mailboxes in the local Web UI with `amail web`.
