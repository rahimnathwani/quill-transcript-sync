#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")" && pwd)"
PYTHON_BIN="$(command -v python3)"
SCRIPT_PATH="$REPO_DIR/quill_sync.py"
TEMPLATE_PATH="$REPO_DIR/launchd/com.rahim.quill-transcript-sync.plist.template"
LABEL="com.rahim.quill-transcript-sync"
PLIST_PATH="$HOME/Library/LaunchAgents/${LABEL}.plist"
DB_PATH="$HOME/Library/Application Support/Quill/quill.db"

if [ -n "${1:-}" ]; then
  OUTPUT_DIR="$1"
else
  OUTPUT_DIR="$("$PYTHON_BIN" - <<'PY'
import json, os, sqlite3
from pathlib import Path

db = Path.home() / "Library/Application Support/Quill/quill.db"
fallback = str(Path.home() / "Documents/OpenOats")
if not db.exists():
    print(fallback)
    raise SystemExit(0)
try:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5.0)
    row = conn.execute("SELECT setting FROM Setting WHERE name = 'obsidianVaultPath'").fetchone()
    conn.close()
    if row and row[0]:
        val = str(row[0]).strip()
        if val.startswith('"') and val.endswith('"'):
            val = json.loads(val)
        if val:
            print(os.path.expanduser(val))
            raise SystemExit(0)
except Exception:
    pass
print(fallback)
PY
)"
fi

mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs" "$OUTPUT_DIR"
chmod +x "$SCRIPT_PATH" "$REPO_DIR/install.sh" "$REPO_DIR/uninstall.sh"

"$PYTHON_BIN" - "$TEMPLATE_PATH" "$PLIST_PATH" "$PYTHON_BIN" "$SCRIPT_PATH" "$OUTPUT_DIR" "$HOME" <<'PY'
import sys
from pathlib import Path

template_path, plist_path, py_bin, script_path, out_dir, home_dir = sys.argv[1:7]
content = Path(template_path).read_text(encoding="utf-8")
content = (
    content.replace("__PYTHON__", py_bin)
    .replace("__SCRIPT__", script_path)
    .replace("__OUTPUT_DIR__", out_dir)
    .replace("__HOME__", home_dir)
)
Path(plist_path).write_text(content, encoding="utf-8")
PY

echo "Installed LaunchAgent plist: $PLIST_PATH"
echo "Output directory: $OUTPUT_DIR"

echo "Running initial sync..."
"$PYTHON_BIN" "$SCRIPT_PATH" --output-dir "$OUTPUT_DIR"

UID_NUM="$(id -u)"
launchctl bootout "gui/${UID_NUM}/${LABEL}" 2>/dev/null || true
launchctl bootstrap "gui/${UID_NUM}" "$PLIST_PATH"

echo "LaunchAgent loaded: ${LABEL}"
echo "Log file: $HOME/Library/Logs/quill-transcript-sync.log"
