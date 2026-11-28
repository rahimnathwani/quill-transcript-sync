#!/usr/bin/env bash
set -euo pipefail

LABEL="com.rahim.quill-transcript-sync"
PLIST_PATH="$HOME/Library/LaunchAgents/${LABEL}.plist"
UID_NUM="$(id -u)"

launchctl bootout "gui/${UID_NUM}/${LABEL}" 2>/dev/null || true

if [ -f "$PLIST_PATH" ]; then
  rm -f "$PLIST_PATH"
  echo "Removed $PLIST_PATH"
else
  echo "Plist not found at $PLIST_PATH"
fi

echo "LaunchAgent unloaded. Exported Markdown files and sync state (~/.local/state/quill-transcript-sync) were left intact."
