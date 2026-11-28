# quill-transcript-sync

Automatically exports meeting transcripts from the [Quill](https://quillmeetings.com/) desktop app's local SQLite database (`~/Library/Application Support/Quill/quill.db`) to Obsidian-compatible Markdown files via a macOS `launchd` LaunchAgent.

## Features

- **Zero dependencies:** Uses Python 3 standard library only.
- **Read-only on Quill:** Opens `quill.db` in SQLite read-only mode so it never locks or interferes with Quill.
- **Exact Quill export formatting:** Replicates Quill's block merging, speaker resolution (`Contact` + `ContactMeeting`), word replacements (`Replacements`), timestamp formatting, and filename sanitization.
- **Backfill + continuous sync:** Exports all historical transcripts with >= 50 words (configurable) and watches `quill.db` / `quill.db-wal` for new or updated meetings.
- **Tracks edits & renames:** If you later label speakers or rename a meeting in Quill, the corresponding `.md` file is updated or renamed automatically.
- **Collision-safe & adoption-aware:** Adopts existing manually exported `.md` files when content matches and disambiguates same-day title collisions with `HHMM` suffixes.

## Installation (macOS)

```bash
git clone git@github.com:rahimnathwani/quill-transcript-sync.git
cd quill-transcript-sync
./install.sh
```

By default, `install.sh` reads your saved `obsidianVaultPath` from Quill's database (falling back to `~/Documents/OpenOats`). To specify a custom destination directory:

```bash
./install.sh /path/to/your/markdown/folder
```

## CLI Usage

```bash
# Preview what would be created, adopted, updated, or skipped
python3 quill_sync.py --dry-run --verbose

# Run a sync manually
python3 quill_sync.py --output-dir ~/Documents/OpenOats --min-words 50
```

## Logs & State

- **LaunchAgent plist:** `~/Library/LaunchAgents/com.rahim.quill-transcript-sync.plist`
- **Log file:** `~/Library/Logs/quill-transcript-sync.log`
- **Sync state:** `~/.local/state/quill-transcript-sync/state.json`

## Uninstall

```bash
./uninstall.sh
```
