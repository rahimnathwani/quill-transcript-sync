# quill-transcript-sync

Automatically exports meeting transcripts from the [Quill](https://quillmeetings.com/) desktop app's local SQLite database (`~/Library/Application Support/Quill/quill.db`) to Obsidian-compatible Markdown files via a macOS `launchd` LaunchAgent.

## Features

- **Zero dependencies:** Uses Python 3 standard library only.
- **Never touches Quill's live database:** Each run reads an APFS clone of `quill.db` (instant, no extra disk), taken only when no write is in progress (no `quill.db-journal`) and the file did not change during the clone. Runs are skipped while Quill is recording. See *Why snapshots* below.
- **Exact Quill export formatting:** Replicates Quill's block merging, speaker resolution (`Contact` + `ContactMeeting`), word replacements (`Replacements`), timestamp formatting, and filename sanitization.
- **Backfill + continuous sync:** Exports all historical transcripts with >= 50 words (configurable), then re-syncs every 5 minutes.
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

## Why snapshots

Quill keeps `quill.db` in rollback-journal mode, where any open reader blocks Quill from committing. An earlier version read the live file (`mode=ro`) on every database change. During recordings its full-table read held the lock long enough for a Quill write to time out. Quill (Prisma 5.4.2) does not recover from that timeout: its connection is left inside an open transaction, so every later write fails with `cannot start a transaction within a transaction`, including **Stop recording**, until Quill is force-quit. Reading a clone removes that interaction entirely.

```bash
# Run even while Quill is recording (manual use)
python3 quill_sync.py --during-recording
```

## Logs & State

- **LaunchAgent plist:** `~/Library/LaunchAgents/com.rahim.quill-transcript-sync.plist`
- **Log file:** `~/Library/Logs/quill-transcript-sync.log`
- **Sync state:** `~/.local/state/quill-transcript-sync/state.json`

## Uninstall

```bash
./uninstall.sh
```
