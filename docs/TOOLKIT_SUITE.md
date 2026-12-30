# Agent Mail Toolkit Suite Architecture

The Agent Mail ecosystem follows an **independent repos + thin protocol + shared desktop host + suite entrypoint** model:

- **Independent repositories**: Each component stays in its own repository with its own release lifecycle and zero monorepo coupling.
- **Thin local protocol**: Components communicate over stable local HTTP (`/api/v1/*`) and CLI contracts rather than importing each other's internals.
- **Glass Island shared host**: Desktop badges, floating notifications, and quick views are hosted in Glass Island instead of duplicating native shells per tool.
- **Suite entrypoint**: `amail suite` provides a single declarative status and install/upgrade command without merging repositories.

## Suite Components

| Tool ID | Repository | Required | Local Interface / Port | Role |
| --- | --- | --- | --- | --- |
| `agent_mail` | `inchinaxiaofeng/AgentMail` | Yes | `amail`, `amail-web` (`127.0.0.1:8765`) | Mail store, CLI, MCP server, Web UI, `/api/v1` protocol |
| `glass-island` | `inchinaxiaofeng/GlassIsland` | No | `GlassIsland.app` / `glass-island` | Shared desktop floating HUD host |
| `clawd-studio-kit` | `inchinaxiaofeng/clawd-studio-kit` | No | `agy-hud` (`127.0.0.1:23338`) | Local studio HUD & workflow companion |
| `relay` | `inchinaxiaofeng/TreeV4` | No | `tree-relay` / `amail-relay` | Remote relay and cross-machine transport bridge |
| `ppt-squad` | External collaboration layer | No | Mounted team mailbox (`ppt`) | Optional external collaboration workflow layer |

## CLI Usage

Check which components are installed and reachable locally (missing optional tools never fail the command):

```bash
amail suite status
amail suite status --json
```

Preview or run per-tool install/upgrade guidance:

```bash
amail suite install --dry-run
amail suite install agent_mail glass-island --dry-run
```
