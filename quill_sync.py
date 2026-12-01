#!/usr/bin/env python3
"""Sync Quill meeting transcripts from quill.db to Markdown files."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unicodedata
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any

DEFAULT_DB_PATH = Path("~/Library/Application Support/Quill/quill.db").expanduser()
DEFAULT_FALLBACK_OUTPUT_DIR = Path("~/Documents/OpenOats").expanduser()
DEFAULT_STATE_PATH = Path("~/.local/state/quill-transcript-sync/state.json").expanduser()

UUID_IMPORT_RE = re.compile(
    r"^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}_"
)
TERMINAL_TRANSCRIPT_STATES = ("complete", "imported", "fixed")


RECORDING_PROCESS_PATTERN = "quill-audioFmtConvert"


class DatabaseBusyError(RuntimeError):
    """Raised when Quill is mid-write and no consistent snapshot could be taken."""


def is_recording() -> bool:
    """True while Quill's audio capture helper is running (i.e. a meeting is being recorded)."""
    try:
        result = subprocess.run(
            ["/usr/bin/pgrep", "-f", RECORDING_PROCESS_PATTERN],
            capture_output=True,
            check=False,
        )
    except OSError:
        return False
    return result.returncode == 0


def _file_sig(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    return (st.st_size, st.st_mtime_ns)


def _clone_file(src: Path, dst: Path) -> None:
    """APFS clone (copy-on-write, instant) with a plain-copy fallback. Takes no SQLite locks."""
    result = subprocess.run(
        ["/bin/cp", "-c", str(src), str(dst)], capture_output=True, check=False
    )
    if result.returncode != 0:
        shutil.copyfile(src, dst)


def snapshot_db(
    db_path: Path, snap_dir: Path, retries: int = 3, delay_s: float = 2.0
) -> Path:
    """Copy quill.db into snap_dir without touching SQLite's locks, and return the copy's path.

    Reading the live database holds a SHARED lock, which in rollback-journal mode
    blocks Quill from committing. Quill (Prisma 5.4) does not recover from the
    resulting timeout: its connection stays stuck in an open transaction and every
    later write fails, including "stop meeting". So this script never opens the live
    file with SQLite. It clones the file and only accepts the clone if no write was
    in progress (no -journal) and the file did not change while it was copied.
    """
    if not db_path.exists():
        raise FileNotFoundError(f"Quill database not found: {db_path}")

    journal = db_path.with_name(db_path.name + "-journal")
    wal = db_path.with_name(db_path.name + "-wal")
    snap_dir.mkdir(parents=True, exist_ok=True)
    snap_db = snap_dir / db_path.name
    snap_wal = snap_dir / wal.name

    for attempt in range(retries):
        for stale in (snap_db, snap_wal, snap_dir / (db_path.name + "-shm")):
            stale.unlink(missing_ok=True)
        if not journal.exists():
            before = (_file_sig(db_path), _file_sig(wal))
            _clone_file(db_path, snap_db)
            if before[1] is not None:
                _clone_file(wal, snap_wal)
            after = (_file_sig(db_path), _file_sig(wal))
            if before == after and not journal.exists():
                return snap_db
        if attempt < retries - 1:
            time.sleep(delay_s)

    raise DatabaseBusyError("Quill is writing to its database")


def connect_snapshot(snap_db: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(snap_db))
    conn.row_factory = sqlite3.Row
    return conn


def resolve_output_dir(conn: sqlite3.Connection, cli_output_dir: str | None) -> Path:
    """Resolve destination directory from CLI arg, env var, Quill Setting, or default."""
    if cli_output_dir:
        return Path(cli_output_dir).expanduser()
    env_dir = os.environ.get("QUILL_SYNC_OUTPUT_DIR")
    if env_dir:
        return Path(env_dir).expanduser()
    try:
        row = conn.execute(
            "SELECT setting FROM Setting WHERE name = 'obsidianVaultPath'"
        ).fetchone()
        if row and row["setting"]:
            val = str(row["setting"]).strip()
            # Setting values may be JSON-encoded strings or raw strings.
            if val.startswith('"') and val.endswith('"'):
                val = json.loads(val)
            if val:
                return Path(val).expanduser()
    except (sqlite3.Error, json.JSONDecodeError):
        pass
    return DEFAULT_FALLBACK_OUTPUT_DIR


def format_timestamp(ms: float) -> str:
    """Format millisecond offset as M:SS or H:MM:SS, clamped to >= 0."""
    total_seconds = max(0, int(ms // 1000))
    hours = total_seconds // 3600
    minutes = (total_seconds % 3600) // 60
    seconds = total_seconds % 60
    if hours > 0:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes}:{seconds:02d}"


def format_name(name: str | None, all_names: list[str | None]) -> str:
    """Replicate Quill's formatName helper (first name, plus last initial if ambiguous)."""
    if not name:
        return ""
    parts = name.split(" ")
    first_name = parts[0]
    last_name = parts[1] if len(parts) > 1 else ""
    has_duplicate = any(
        n
        and n != name
        and n.split(" ")[0].lower() == first_name.lower()
        for n in all_names
    )
    if has_duplicate and last_name:
        return f"{first_name} {last_name[0]}."
    return first_name


def build_speaker_name_map(
    speakers: list[dict[str, Any]], all_names: list[str]
) -> dict[str, str]:
    """Map stringified speaker_id to formatted speaker display name."""
    name_map: dict[str, str] = {}
    for index, speaker in enumerate(speakers):
        speaker_id = speaker.get("speaker_id")
        if speaker_id is None:
            continue
        raw_name = speaker.get("contact_name") or speaker.get("suggested_name")
        key = str(speaker_id)
        if raw_name:
            name_map[key] = format_name(raw_name, all_names)
        else:
            name_map[key] = f"Speaker {index + 1}"
    return name_map


def replace_in_transcript(selection: str, replacement: str, transcript: str) -> str:
    """Apply a word-boundary replacement matching Quill's replaceInTranscript."""
    if not transcript or not selection:
        return transcript
    pattern = re.compile(rf"\b{re.escape(selection)}\b")
    return pattern.sub(lambda _: replacement, transcript)


def speaker_ids_possibly_same(block1: dict[str, Any], block2: dict[str, Any]) -> bool:
    """Return True if either speaker_id is missing or both match."""
    s1 = block1.get("speaker_id")
    s2 = block2.get("speaker_id")
    if s1 is None or s2 is None:
        return True
    return s1 == s2


def merge_blocks(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Replicate Quill's mergeBlocks phrase-merging algorithm."""
    merged: list[dict[str, Any]] = []
    remaining: deque[dict[str, Any]] = deque(dict(b) for b in blocks)

    while remaining:
        new_block = dict(remaining.popleft())
        while remaining:
            next_block = remaining[0]
            trimmed = (new_block.get("text") or "").strip()
            end_of_sentence = bool(trimmed) and trimmed[-1] in ("。", "-", ".", "!", "?")

            if (
                new_block.get("source") == next_block.get("source")
                and (next_block["from"] - new_block["to"]) == 0
                and not end_of_sentence
                and speaker_ids_possibly_same(new_block, next_block)
            ):
                new_block["to"] = next_block["to"]
                ntext = next_block.get("text") or ""
                lowered = (ntext[0].lower() + ntext[1:]) if ntext else ""
                new_block["text"] = f"{new_block.get('text', '')} {lowered}"
                if new_block.get("speaker_id") is None and next_block.get("speaker_id") is not None:
                    new_block["speaker_id"] = next_block["speaker_id"]
                remaining.popleft()
            elif (
                len(remaining) > 1
                and new_block.get("source") != next_block.get("source")
                and remaining[1].get("source") == new_block.get("source")
                and speaker_ids_possibly_same(new_block, remaining[1])
                and bool(re.match(r"^[a-z]", remaining[1].get("text") or ""))
            ):
                first = remaining.popleft()
                b2 = remaining.popleft()
                remaining.appendleft(first)
                new_block["text"] = f"{new_block.get('text', '')} {b2.get('text', '')}"
                new_block["to"] = b2["to"]
                if new_block.get("speaker_id") is None and b2.get("speaker_id") is not None:
                    new_block["speaker_id"] = b2["speaker_id"]
            else:
                break

        merged.append(new_block)

    return merged


def capitalize_block(block: dict[str, Any]) -> dict[str, Any]:
    """Capitalize block text and normalize trailing punctuation like Quill."""
    out = dict(block)
    text = out.get("text") or ""
    if text:
        text = text[0].upper() + text[1:]
    text = re.sub(r",$", "", text)
    if not re.search(r'[.!?\"-]$', text) and out.get("source") != "note":
        text += "..."
    out["text"] = text
    return out


def group_blocks_by_source(blocks: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Replicate Quill's groupBlocksBySource grouping and low-mic fallback."""
    if not blocks:
        return []

    current_source = blocks[0].get("source")
    current_speaker_id = blocks[0].get("speaker_id")

    source_char_count: dict[str, int] = {}
    for block in blocks:
        src = block.get("source")
        source_char_count[src] = source_char_count.get(src, 0) + len(block.get("text") or "")

    working_blocks = [dict(b) for b in blocks]
    if (
        "mic" in source_char_count
        and "system" in source_char_count
        and source_char_count["mic"] < source_char_count["system"] * 0.03
    ):
        for b in working_blocks:
            if b.get("source") == "mic":
                b["source"] = "system"

    grouped: list[list[dict[str, Any]]] = []
    current_group: list[dict[str, Any]] = []

    for index, raw_block in enumerate(working_blocks):
        block = capitalize_block(raw_block)
        bsid = block.get("speaker_id")
        if (
            block.get("source") == current_source
            and not bsid
            and not current_speaker_id
        ) or (bsid and bsid == current_speaker_id):
            current_group.append(block)
        else:
            grouped.append(current_group)
            current_group = [block]
            current_source = block.get("source")
            current_speaker_id = bsid

        if index == len(working_blocks) - 1:
            grouped.append(current_group)

    return [g for g in grouped if g]


def format_transcript_markdown(
    audio_transcript: str,
    speakers: list[dict[str, Any]],
    replacements: list[tuple[str, str]],
) -> str:
    """Format a meeting's audio_transcript identically to Quill's Obsidian markdown export."""
    if not audio_transcript:
        return ""

    try:
        transcript_json = json.loads(audio_transcript)
    except (json.JSONDecodeError, TypeError):
        return audio_transcript.replace("\\[", "[").replace("\\]", "]")

    blocks = transcript_json.get("blocks") if isinstance(transcript_json, dict) else None
    if not blocks:
        return ""

    audio_blocks = [
        b for b in blocks if b.get("source") not in ("note", "screenshot")
    ]
    if not audio_blocks:
        return ""

    recording_start = transcript_json.get("startTime")
    if recording_start is None:
        recording_start = audio_blocks[0]["from"]

    all_names = [
        s["contact_name"] or s["suggested_name"]
        for s in speakers
        if (s.get("contact_name") or s.get("suggested_name"))
    ]
    speaker_name_map = build_speaker_name_map(speakers, all_names)

    merged = merge_blocks(audio_blocks)
    grouped = group_blocks_by_source(merged)

    sections: list[str] = []
    for group in grouped:
        text = " ".join(b.get("text") or "" for b in group)
        for selection, replacement in replacements:
            text = replace_in_transcript(selection, replacement, text)

        speaker_id = group[0].get("speaker_id")
        name = speaker_name_map.get(str(speaker_id)) if speaker_id is not None else None
        offset_ms = group[0]["from"] - recording_start
        timestamp = format_timestamp(offset_ms)
        label = name if name else "Speaker"
        sections.append(f"**{label}** ({timestamp})\n{text}")

    markdown = "\n\n".join(sections)
    return markdown.replace("\\[", "[").replace("\\]", "]")


def compute_meeting_title(row: dict[str, Any]) -> str | None:
    """Replicate Quill's computeMeetingTitle with readable fallback for UUID-titled imports."""
    manual = row.get("manualTitle")
    event = row.get("eventTitle")
    llm = row.get("llmTitle")
    title = row.get("title")
    transcript_meta = row.get("transcript_meta")

    if (
        transcript_meta == "imported"
        and isinstance(manual, str)
        and UUID_IMPORT_RE.match(manual)
        and llm
    ):
        return llm

    result = manual or event or llm or None
    if not result and title:
        if ":" in title:
            result = ":".join(title.split(":")[1:]).strip()
        else:
            result = title
    return result


def sanitize_for_filename(text: str | None) -> str:
    """Replicate Quill's sanitizeForFilename helper."""
    if not text or not isinstance(text, str):
        return "untitled"

    result = unicodedata.normalize("NFD", text)
    result = re.sub(r"[\u0000-\u001f\u007f-\u009f]", "", result)
    result = re.sub(
        r"[\s\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]",
        " ",
        result,
    )
    result = re.sub(r"[\u200b-\u200d\u2060\ufeff]", "", result)
    result = re.sub(r'[:/<>"|?*\\]', "", result)
    result = re.sub(r"[\[\]()]", " ", result)
    result = re.sub(r"[{}^~`]", "", result)
    result = re.sub(r"\s+", " ", result)
    result = re.sub(r"\s", "-", result)
    result = re.sub(r"-+", "-", result)
    result = re.sub(r"^-+|-+$", "", result)
    result = re.sub(r"^\.{2,}", "", result)
    result = re.sub(r"^\.$", "", result)
    result = result.strip()
    return result or "untitled"


def build_base_filename(start_ms: int | None, title: str | None) -> str:
    """Build Quill's default Obsidian markdown filename: YYYY-MM-DD <Title>_.md."""
    date_prefix = ""
    if start_ms is not None:
        dt = datetime.fromtimestamp(start_ms / 1000.0)
        date_prefix = dt.strftime("%Y-%m-%d ")

    if title:
        meeting_title = sanitize_for_filename(title)[:30].strip() + "_"
    else:
        meeting_title = "meeting_"

    filename = f"{date_prefix}{meeting_title}.md"
    return re.sub(r"[/\\]", "-", filename)


def sha256_text(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def normalize_for_adoption(content: str) -> str:
    """Extract normalized body snippet for matching manually exported files."""
    # Strip speaker headers (**Name** (M:SS)) so label edits still match.
    body = re.sub(r"\*\*[^*\n]+\*\*\s*\(\d+(?::\d{2}){1,2}\)\s*", "", content)
    return re.sub(r"\s+", "", body)[:200]


def content_matches_existing(disk_text: str, rendered: str) -> bool:
    if sha256_text(disk_text) == sha256_text(rendered):
        return True
    disk_norm = normalize_for_adoption(disk_text)
    rendered_norm = normalize_for_adoption(rendered)
    return bool(disk_norm) and disk_norm == rendered_norm


def choose_filename(
    meeting_id: str,
    base_filename: str,
    start_ms: int | None,
    claimed: dict[str, str],
    output_dir: Path,
    current_filename: str | None = None,
) -> str:
    """Pick an available filename, disambiguating collisions with HHMM and meeting ID."""
    stem = base_filename[:-3] if base_filename.endswith(".md") else base_filename
    time_suffix = ""
    if start_ms is not None:
        time_suffix = datetime.fromtimestamp(start_ms / 1000.0).strftime("%H%M")

    candidates = [base_filename]
    if time_suffix:
        candidates.append(f"{stem}_{time_suffix}.md")
        candidates.append(f"{stem}_{time_suffix}_{meeting_id[:6]}.md")
    else:
        candidates.append(f"{stem}_{meeting_id[:6]}.md")

    for candidate in candidates:
        owner = claimed.get(candidate)
        if owner is not None and owner != meeting_id:
            continue
        if candidate == current_filename or not (output_dir / candidate).exists():
            return candidate

    # Final fallback if somehow all above exist on disk unclaimed.
    idx = 2
    while True:
        candidate = f"{stem}_{meeting_id[:6]}_{idx}.md"
        owner = claimed.get(candidate)
        if owner in (None, meeting_id) and (
            candidate == current_filename or not (output_dir / candidate).exists()
        ):
            return candidate
        idx += 1


def atomic_write_text(target_path: Path, content: str) -> None:
    """Atomically write UTF-8 text to target_path via a temp file in the same directory."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=".quill-sync-", suffix=".tmp", dir=str(target_path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.replace(tmp_name, target_path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def load_state(state_path: Path) -> dict[str, Any]:
    if not state_path.exists():
        return {"version": 1, "meetings": {}}
    with state_path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict) or not isinstance(data.get("meetings"), dict):
        return {"version": 1, "meetings": {}}
    return data


def save_state(state_path: Path, state: dict[str, Any]) -> None:
    atomic_write_text(state_path, json.dumps(state, indent=2, sort_keys=True) + "\n")


def sync_meetings(
    db_path: Path,
    output_dir: Path | None,
    state_path: Path,
    min_words: int = 50,
    dry_run: bool = False,
    verbose: bool = False,
) -> dict[str, int]:
    """Run one sync pass from quill.db to output_dir. Returns action counters."""
    stats = {
        "created": 0,
        "updated": 0,
        "renamed": 0,
        "adopted": 0,
        "unchanged": 0,
        "skipped": 0,
    }

    # Snapshot lives next to the state file: same APFS volume as ~/Library, so the
    # clone is instant and costs no disk space. Removed when the pass ends.
    state_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".snapshot-", dir=state_path.parent) as snap_dir:
        conn = connect_snapshot(snapshot_db(db_path, Path(snap_dir)))
        try:
            return _sync_from_conn(conn, output_dir, state_path, stats, min_words, dry_run, verbose)
        finally:
            conn.close()


def _sync_from_conn(
    conn: sqlite3.Connection,
    output_dir: Path | None,
    state_path: Path,
    stats: dict[str, int],
    min_words: int,
    dry_run: bool,
    verbose: bool,
) -> dict[str, int]:
    dest_dir = output_dir if output_dir is not None else resolve_output_dir(conn, None)
    if not dry_run:
        dest_dir.mkdir(parents=True, exist_ok=True)

    replacements = [
        (row["selection"], row["replacement"])
        for row in conn.execute("SELECT selection, replacement FROM Replacements")
    ]

    meetings = conn.execute(
        """
        SELECT id, start, end, title, manualTitle, eventTitle, llmTitle,
               word_count, audio_transcript, transcript_meta, automationsCompletedAt
        FROM Meeting
        WHERE deleteDate IS NULL
          AND (hidden IS NULL OR hidden = 0)
          AND audio_transcript IS NOT NULL
          AND length(audio_transcript) > 0
          AND end IS NOT NULL
        ORDER BY start ASC, id ASC
        """
    ).fetchall()

    state = load_state(state_path)
    meetings_state: dict[str, dict[str, Any]] = state["meetings"]
    claimed: dict[str, str] = {
        meta["filename"]: mid
        for mid, meta in meetings_state.items()
        if meta.get("filename")
    }

    now_ms = int(time.time() * 1000)
    now_iso = datetime.now().astimezone().isoformat(timespec="seconds")

    # Build prepared items first so adoption claims run cleanly.
    prepared: list[dict[str, Any]] = []
    for row in meetings:
        row_dict = dict(row)
        mid = row_dict["id"]
        t_meta = row_dict.get("transcript_meta")
        end_ms = row_dict.get("end")

        if (
            t_meta not in TERMINAL_TRANSCRIPT_STATES
            and end_ms is not None
            and (now_ms - int(end_ms)) < 120_000
        ):
            stats["skipped"] += 1
            if verbose:
                print(f"[skip] {mid}: active/recent non-terminal meeting ({t_meta})")
            continue

        word_count = row_dict.get("word_count")
        if word_count is not None and int(word_count) < min_words:
            stats["skipped"] += 1
            if verbose:
                print(f"[skip] {mid}: word_count={word_count} < {min_words}")
            continue

        speaker_rows = conn.execute(
            """
            SELECT cm.speaker_id, c.name AS contact_name, cm.suggested_name
            FROM ContactMeeting cm
            LEFT JOIN Contact c ON cm.contact_id = c.id
            WHERE cm.meeting_id = ?
            ORDER BY cm.rowid ASC
            """,
            (mid,),
        ).fetchall()
        speakers = [dict(s) for s in speaker_rows]

        rendered = format_transcript_markdown(
            row_dict["audio_transcript"], speakers, replacements
        )
        if not rendered.strip():
            stats["skipped"] += 1
            if verbose:
                print(f"[skip] {mid}: empty formatted transcript")
            continue

        if word_count is None and len(rendered.split()) < min_words:
            stats["skipped"] += 1
            if verbose:
                print(f"[skip] {mid}: rendered words < {min_words}")
            continue

        title = compute_meeting_title(row_dict)
        base_filename = build_base_filename(row_dict.get("start"), title)
        prepared.append(
            {
                "id": mid,
                "start": row_dict.get("start"),
                "title": title,
                "base_filename": base_filename,
                "rendered": rendered,
                "content_hash": sha256_text(rendered),
            }
        )

    # Pass 1: Adopt pre-existing manual exports before creating disambiguated files.
    adopted_ids: set[str] = set()
    for item in prepared:
        mid = item["id"]
        if mid in meetings_state:
            continue
        base = item["base_filename"]
        if base in claimed:
            continue
        disk_path = dest_dir / base
        if disk_path.exists():
            try:
                disk_text = disk_path.read_text(encoding="utf-8")
            except OSError:
                continue
            if content_matches_existing(disk_text, item["rendered"]):
                claimed[base] = mid
                adopted_ids.add(mid)
                disk_hash = sha256_text(disk_text)
                if disk_hash != item["content_hash"]:
                    if not dry_run:
                        atomic_write_text(disk_path, item["rendered"])
                    stats["updated"] += 1
                    if verbose:
                        print(f"[adopt+update] {mid} -> {base}")
                else:
                    stats["adopted"] += 1
                    if verbose:
                        print(f"[adopt] {mid} -> {base}")

                meetings_state[mid] = {
                    "filename": base,
                    "content_hash": item["content_hash"],
                    "title": item["title"],
                    "exported_at": now_iso,
                }

    # Pass 2: Handle new exports and updates/renames to tracked meetings.
    state_changed = bool(adopted_ids)
    for item in prepared:
        mid = item["id"]
        if mid in adopted_ids:
            continue

        prev = meetings_state.get(mid)
        if prev is None:
            target_filename = choose_filename(
                mid, item["base_filename"], item["start"], claimed, dest_dir
            )
            target_path = dest_dir / target_filename
            if not dry_run:
                atomic_write_text(target_path, item["rendered"])
            claimed[target_filename] = mid
            meetings_state[mid] = {
                "filename": target_filename,
                "content_hash": item["content_hash"],
                "title": item["title"],
                "exported_at": now_iso,
            }
            stats["created"] += 1
            state_changed = True
            if verbose:
                print(f"[create] {mid} -> {target_filename}")
            continue

        old_filename = prev.get("filename")
        old_hash = prev.get("content_hash")
        target_filename = choose_filename(
            mid,
            item["base_filename"],
            item["start"],
            claimed,
            dest_dir,
            current_filename=old_filename,
        )
        target_path = dest_dir / target_filename
        needs_rename = bool(old_filename and target_filename != old_filename)
        needs_write = (
            item["content_hash"] != old_hash
            or needs_rename
            or not target_path.exists()
        )

        if not needs_write:
            stats["unchanged"] += 1
            continue

        if not dry_run:
            atomic_write_text(target_path, item["rendered"])
            if needs_rename and old_filename:
                old_path = dest_dir / old_filename
                # Only remove the old file if no other meeting owns it.
                if old_path.exists() and claimed.get(old_filename) in (None, mid):
                    old_path.unlink()

        if old_filename and claimed.get(old_filename) == mid and needs_rename:
            del claimed[old_filename]
        claimed[target_filename] = mid
        meetings_state[mid] = {
            "filename": target_filename,
            "content_hash": item["content_hash"],
            "title": item["title"],
            "exported_at": now_iso,
        }
        state_changed = True
        if needs_rename:
            stats["renamed"] += 1
            if verbose:
                print(f"[rename] {mid}: {old_filename} -> {target_filename}")
        else:
            stats["updated"] += 1
            if verbose:
                print(f"[update] {mid} -> {target_filename}")

    if state_changed and not dry_run:
        save_state(state_path, state)

    return stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Sync Quill meeting transcripts to Obsidian-compatible Markdown files."
    )
    parser.add_argument(
        "--db-path",
        type=Path,
        default=DEFAULT_DB_PATH,
        help=f"Path to quill.db (default: {DEFAULT_DB_PATH})",
    )
    parser.add_argument(
        "--output-dir",
        type=str,
        default=None,
        help="Destination directory for Markdown files (default: Quill obsidianVaultPath or ~/Documents/OpenOats)",
    )
    parser.add_argument(
        "--state-path",
        type=Path,
        default=DEFAULT_STATE_PATH,
        help=f"Path to sync state JSON (default: {DEFAULT_STATE_PATH})",
    )
    parser.add_argument(
        "--min-words",
        type=int,
        default=50,
        help="Skip transcripts with fewer than this many words (default: 50)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print planned actions without writing files or updating state",
    )
    parser.add_argument(
        "--during-recording",
        action="store_true",
        help="Run even while Quill is recording (default: skip; the meeting isn't exportable yet anyway)",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Print per-meeting sync actions",
    )
    args = parser.parse_args(argv)

    resolved_output = Path(args.output_dir).expanduser() if args.output_dir else None

    if not args.during_recording and is_recording():
        print(f"[{datetime.now().isoformat(timespec='seconds')}] Quill is recording; skipping this run.")
        return 0

    lock_fh = None
    if not args.dry_run:
        args.state_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = args.state_path.parent / "sync.lock"
        lock_fh = lock_path.open("w", encoding="utf-8")
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(f"[{datetime.now().isoformat(timespec='seconds')}] Another sync is already running; exiting.")
            return 0

    prefix = "[dry-run] " if args.dry_run else ""
    ts = datetime.now().isoformat(timespec="seconds")

    try:
        stats = sync_meetings(
            db_path=args.db_path.expanduser(),
            output_dir=resolved_output,
            state_path=args.state_path.expanduser(),
            min_words=args.min_words,
            dry_run=args.dry_run,
            verbose=args.verbose,
        )
    except DatabaseBusyError:
        print(
            f"[{ts}] {prefix}Quill is writing to its database; skipping this run and will retry automatically."
        )
        return 0
    finally:
        if lock_fh is not None:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            lock_fh.close()

    print(
        f"[{ts}] {prefix}Quill sync complete: "
        f"{stats['created']} created, {stats['updated']} updated, "
        f"{stats['renamed']} renamed, {stats['adopted']} adopted, "
        f"{stats['unchanged']} unchanged, {stats['skipped']} skipped"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
