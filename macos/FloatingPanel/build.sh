#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
# An existing installation may live outside the checkout. Build from this
# repository even when replacing that copy, leaving any live drafts alone.
output_dir="${AGENT_MAIL_FLOAT_DIR:-$(dirname "$PWD")}"
[[ "$output_dir" = /* && -d "$output_dir" ]] || { echo "Expected an existing absolute output directory" >&2; exit 2; }
target="$output_dir/Agent Mail Float.app"
if [[ -n "${1:-}" && "$1" != "--test" ]]; then echo "usage: $0 [--test]" >&2; exit 2; fi
opts=(-O)
temp=$(mktemp -d "$PWD/.build.XXXXXXXX")
out="$temp/Agent Mail Float.app"
trap 'if [[ -n "${pid:-}" ]]; then kill "$pid" 2>/dev/null || true; wait "$pid" 2>/dev/null || true; fi; rm -rf "$temp"' EXIT
if [[ "${1:-}" == "--test" ]]; then
    out="$temp/AgentMailTest.app"
    opts=(-D TEST test.swift)
fi
mkdir -p "$out/Contents/"{MacOS,Resources}
cp Info.plist "$out/Contents/"
if [[ "${1:-}" == "--test" ]]; then
    plutil -replace CFBundleIdentifier -string local.agentmail.float.test "$out/Contents/Info.plist"
fi
cp identity.js panel.js panel.css "$out/Contents/Resources/"
mkdir "$temp/Mail.iconset"
swift icon.swift "$temp/Mail.iconset"
iconutil -c icns "$temp/Mail.iconset" -o "$out/Contents/Resources/Mail.icns"
MACOSX_DEPLOYMENT_TARGET=26.0 swiftc main.swift Island.swift "${opts[@]}" -o "$out/Contents/MacOS/AgentMailFloat"
codesign --force --sign - "$out"
codesign --verify --strict "$out"
if [[ "${1:-}" == "--test" ]]; then
    python3 -B fixture.py "$temp" &
    pid=$!
    for n in {1..100}; do [[ -s "$temp/url" ]] && break; sleep .05; done
    "$out/Contents/MacOS/AgentMailFloat" "$(cat "$temp/url")" "$PWD"
elif [[ ! -e "$target" ]]; then
    mv "$out" "$target"
else
    # Swap signed bundles on the same volume. Never rewrite a running executable
    # or terminate the process that may still hold an unsent draft.
    [[ ! -L "$target" && "$(plutil -extract CFBundleIdentifier raw -o - "$target/Contents/Info.plist")" == local.agentmail.float ]]
    swift - "$out" "$target" <<'SWIFT'
import Darwin
if renamex_np(CommandLine.arguments[1], CommandLine.arguments[2], UInt32(RENAME_SWAP)) != 0 {
    perror("renamex_np")
    exit(1)
}
SWIFT
    if pgrep -x AgentMailFloat >/dev/null; then
        backup=$(mktemp -d "$PWD/.previous.XXXXXXXX")
        mv "$out" "$backup/Agent Mail Float.app.previous"
        echo "Running window preserved. Update takes effect on next launch. Backup in $backup"
    fi
fi
