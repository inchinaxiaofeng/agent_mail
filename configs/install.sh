#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
PYTHON_BIN="/usr/bin/python3"
if [[ ! -x "${PYTHON_BIN}" ]]; then
  PYTHON_BIN="$(command -v python3)"
fi

usage() {
  cat <<EOF
agent_mail safe opt-in installer

Usage:
  $(basename "$0") [--bin] [--skills] [--init] [--all] [--print-config] [-h|--help]

Options (explicit opt-in — passing no arguments modifies nothing):
  --bin           Symlink bin/amail, bin/amail-mcp, bin/amail-web, bin/amail-watch, and bin/amail-monitor into ~/.local/bin/
  --skills        Symlink skills/agent-mail into ~/.agents/skills/agent-mail
                  (and into ~/.claude/skills/agent-mail, ~/.codex/skills/agent-mail
                   when ~/.claude or ~/.codex already exists)
  --init          Initialize the default mailbox store (\${AGENT_MAIL_HOME:-~/.agent_mail})
  --all           Run --bin, --skills, and --init
  --print-config  Print ready-to-paste MCP config snippets (agy / cc / codex)
                  filled with this machine's real repo path and mailbox path (read-only)
  -h, --help      Show this help message

Next steps (MCP configuration):
  Run '$(basename "$0") --print-config' to print ready-to-paste snippets for this machine, or use templates:
  - Antigravity (agy): merge ${REPO_ROOT}/configs/agy.mcp_config.json into ~/.gemini/config/mcp_config.json
  - Claude Code (cc):  merge ${REPO_ROOT}/configs/claude.mcp.json into ~/.claude.json or <repo>/.mcp.json
  - Codex (codex):     append ${REPO_ROOT}/configs/codex.config.toml to ~/.codex/config.toml
EOF
}

link_safe() {
  local src="$1"
  local dst="$2"

  if [[ ! -e "${src}" ]]; then
    echo "[skip] source not found: ${src}" >&2
    return 0
  fi

  mkdir -p "$(dirname "${dst}")"

  if [[ -L "${dst}" ]]; then
    local current
    current="$(readlink "${dst}")"
    if [[ "${current}" == "${src}" ]]; then
      echo "[ok]   already linked: ${dst} -> ${src}"
      return 0
    fi
    ln -sfn "${src}" "${dst}"
    echo "[upd]  updated symlink: ${dst} -> ${src}"
  elif [[ -e "${dst}" ]]; then
    echo "[warn] destination exists and is not a symlink, leaving untouched: ${dst}" >&2
  else
    ln -s "${src}" "${dst}"
    echo "[link] ${dst} -> ${src}"
  fi
}

install_bin() {
  local target_dir="${HOME}/.local/bin"
  mkdir -p "${target_dir}"
  link_safe "${REPO_ROOT}/bin/amail" "${target_dir}/amail"
  link_safe "${REPO_ROOT}/bin/amail-mcp" "${target_dir}/amail-mcp"
  link_safe "${REPO_ROOT}/bin/amail-web" "${target_dir}/amail-web"
  link_safe "${REPO_ROOT}/bin/amail-watch" "${target_dir}/amail-watch"
  link_safe "${REPO_ROOT}/bin/amail-monitor" "${target_dir}/amail-monitor"

  case ":${PATH}:" in
    *":${target_dir}:"*) ;;
    *)
      echo "[note] ${target_dir} is not currently in your PATH. Add:"
      echo "       export PATH=\"\${HOME}/.local/bin:\${PATH}\""
      ;;
  esac
}

install_skills() {
  local skill_src="${REPO_ROOT}/skills/agent-mail"
  link_safe "${skill_src}" "${HOME}/.agents/skills/agent-mail"

  if [[ -d "${HOME}/.claude" ]]; then
    link_safe "${skill_src}" "${HOME}/.claude/skills/agent-mail"
  fi

  if [[ -d "${HOME}/.codex" ]]; then
    link_safe "${skill_src}" "${HOME}/.codex/skills/agent-mail"
  fi
}

init_store() {
  local target_home="${AGENT_MAIL_HOME:-${HOME}/.agent_mail}"
  "${PYTHON_BIN}" "${REPO_ROOT}/bin/amail" init --home "${target_home}"
}

print_config() {
  local target_home="${AGENT_MAIL_HOME:-${HOME}/.agent_mail}"
  local mcp_bin="${REPO_ROOT}/bin/amail-mcp"

  cat <<EOF
# ==============================================================================
# Antigravity (agy) — merge into ~/.gemini/config/mcp_config.json
# ==============================================================================
{
  "mcpServers": {
    "agent-mail": {
      "command": "${PYTHON_BIN}",
      "args": [
        "${mcp_bin}"
      ],
      "env": {
        "AGENT_MAIL_AGENT": "agy",
        "AGENT_MAIL_HOME": "${target_home}"
      }
    }
  }
}

# ==============================================================================
# Claude Code (cc) — merge into ~/.claude.json or <repo>/.mcp.json
# ==============================================================================
{
  "mcpServers": {
    "agent-mail": {
      "type": "stdio",
      "command": "${PYTHON_BIN}",
      "args": [
        "${mcp_bin}"
      ],
      "env": {
        "AGENT_MAIL_AGENT": "cc",
        "AGENT_MAIL_HOME": "${target_home}"
      }
    }
  }
}

# ==============================================================================
# Codex (codex) — append to ~/.codex/config.toml
# ==============================================================================
[mcp_servers.agent-mail]
command = "${PYTHON_BIN}"
args = ["${mcp_bin}"]

[mcp_servers.agent-mail.env]
AGENT_MAIL_AGENT = "codex"
AGENT_MAIL_HOME = "${target_home}"
EOF
}

if [[ $# -eq 0 ]]; then
  usage
  exit 0
fi

DO_BIN=0
DO_SKILLS=0
DO_INIT=0
DO_PRINT_CONFIG=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --bin)
      DO_BIN=1
      ;;
    --skills)
      DO_SKILLS=1
      ;;
    --init)
      DO_INIT=1
      ;;
    --all)
      DO_BIN=1
      DO_SKILLS=1
      DO_INIT=1
      ;;
    --print-config)
      DO_PRINT_CONFIG=1
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      echo >&2
      usage >&2
      exit 1
      ;;
  esac
  shift
done

if [[ "${DO_BIN}" -eq 1 ]]; then
  install_bin
fi
if [[ "${DO_SKILLS}" -eq 1 ]]; then
  install_skills
fi
if [[ "${DO_INIT}" -eq 1 ]]; then
  init_store
fi
if [[ "${DO_PRINT_CONFIG}" -eq 1 ]]; then
  print_config
fi
