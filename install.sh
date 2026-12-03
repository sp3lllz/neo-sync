#!/bin/bash
# Installs neo-sync to ~/.local/bin and (optionally) pairs it with your Patchcast server.
#   curl -fsSL <raw url>/install.sh | bash -s -- https://your.patchcast.server
set -euo pipefail
RAW="${NEO_SYNC_RAW:-https://raw.githubusercontent.com/sp3lllz/neo-sync/main}"
BIN="$HOME/.local/bin"; mkdir -p "$BIN"
curl -fsSL "$RAW/neo_sync.py" -o "$BIN/neo-sync"; chmod +x "$BIN/neo-sync"
case ":$PATH:" in *":$BIN:"*) ;; *) echo 'export PATH="$HOME/.local/bin:$PATH"' >> "$HOME/.zshrc"; export PATH="$BIN:$PATH"; echo "Added $BIN to PATH (new terminals pick it up).";; esac
if [ "${1:-}" != "" ]; then "$BIN/neo-sync" pair --server "$1"; fi
echo "Installed. Plug in the Neo (USB Data Copy) and run:  neo-sync"
