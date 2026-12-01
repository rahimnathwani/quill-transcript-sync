import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import quill_sync  # noqa: E402


def create_test_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE Setting (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            setting TEXT
        );
        CREATE TABLE Contact (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL
        );
        CREATE TABLE Meeting (
            id TEXT PRIMARY KEY,
            start INTEGER,
            end INTEGER,
            title TEXT,
            manualTitle TEXT,
            eventTitle TEXT,
            llmTitle TEXT,
            word_count INTEGER,
            audio_transcript TEXT,
            transcript_meta TEXT,
            automationsCompletedAt INTEGER,
            deleteDate INTEGER,
            hidden INTEGER
        );
        CREATE TABLE ContactMeeting (
            contact_id TEXT,
            speaker_id TEXT NOT NULL,
            meeting_id TEXT NOT NULL,
            suggested_name TEXT
        );
        CREATE TABLE Replacements (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            meeting_id TEXT NOT NULL,
            selection TEXT NOT NULL,
            replacement TEXT NOT NULL
        );
        """
    )
    conn.commit()
    return conn


def make_transcript(words: int, speaker_id: str = "SPK-1", source: str = "system") -> str:
    text = " ".join(["hello"] * words) + "."
    return json.dumps(
        {
            "startTime": 1_700_000_000_000,
            "blocks": [
                {
                    "from": 1_700_000_000_000,
                    "to": 1_700_000_005_000,
                    "text": text,
                    "source": source,
                    "speaker_id": speaker_id,
                }
            ],
        }
    )


class UnitFormattingTests(unittest.TestCase):
    def test_format_timestamp(self):
        self.assertEqual(quill_sync.format_timestamp(-500), "0:00")
        self.assertEqual(quill_sync.format_timestamp(17_000), "0:17")
        self.assertEqual(quill_sync.format_timestamp(3_665_000), "1:01:05")

    def test_format_name(self):
        all_names = ["Rahim Nathwani", "John Smith", "John Doe"]
        self.assertEqual(quill_sync.format_name("Rahim Nathwani", all_names), "Rahim")
        self.assertEqual(quill_sync.format_name("John Smith", all_names), "John S.")
        self.assertEqual(quill_sync.format_name("John Doe", all_names), "John D.")

    def test_sanitize_for_filename(self):
        self.assertEqual(
            quill_sync.sanitize_for_filename("Clickup: contractor (v1)/test?"),
            "Clickup-contractor-v1-test",
        )
        self.assertEqual(quill_sync.sanitize_for_filename("..."), "untitled")
        self.assertEqual(quill_sync.sanitize_for_filename(None), "untitled")

    def test_compute_meeting_title(self):
        self.assertEqual(
            quill_sync.compute_meeting_title(
                {
                    "manualTitle": "Manual",
                    "eventTitle": "Event",
                    "llmTitle": "LLM",
                    "title": "Old: Title",
                    "transcript_meta": "complete",
                }
            ),
            "Manual",
        )
        self.assertEqual(
            quill_sync.compute_meeting_title(
                {
                    "manualTitle": "0EB5E21B-512F-4DD0-8942-E898E0179578_transcription_24FC7311",
                    "eventTitle": None,
                    "llmTitle": "Cognitive Load and Mastery Learning",
                    "title": "0EB5E21B-512F-4DD0-8942-E898E0179578_transcription_24FC7311",
                    "transcript_meta": "imported",
                }
            ),
            "Cognitive Load and Mastery Learning",
        )
        self.assertEqual(
            quill_sync.compute_meeting_title(
                {
                    "manualTitle": None,
                    "eventTitle": None,
                    "llmTitle": None,
                    "title": "Meeting: Weekly Sync",
                    "transcript_meta": "complete",
                }
            ),
            "Weekly Sync",
        )

    def test_merge_blocks_and_interruption_skip(self):
        blocks = [
            {"from": 1000, "to": 2000, "text": "Hello", "source": "mic", "speaker_id": "S1"},
            {"from": 2000, "to": 3000, "text": "World", "source": "mic", "speaker_id": "S1"},
            {"from": 3100, "to": 3400, "text": "Yeah.", "source": "system", "speaker_id": "S2"},
            {"from": 3500, "to": 4000, "text": "and more.", "source": "mic", "speaker_id": "S1"},
        ]
        merged = quill_sync.merge_blocks(blocks)
        self.assertEqual(len(merged), 2)
        self.assertEqual(merged[0]["text"], "Hello world and more.")
        self.assertEqual(merged[1]["text"], "Yeah.")

    def test_group_blocks_mic_threshold_and_capitalize(self):
        long_sys = "x" * 200
        blocks = [
            {"from": 0, "to": 1000, "text": "hi,", "source": "mic", "speaker_id": None},
            {"from": 1000, "to": 2000, "text": long_sys, "source": "system", "speaker_id": None},
        ]
        grouped = quill_sync.group_blocks_by_source(blocks)
        self.assertEqual(len(grouped), 1)
        self.assertEqual(grouped[0][0]["text"], "Hi...")
        self.assertTrue(grouped[0][1]["text"].startswith("X"))

    def test_replace_in_transcript_backslashes(self):
        out = quill_sync.replace_in_transcript("clickup", r"Click\Up", "open clickup now")
        self.assertEqual(out, r"open Click\Up now")
        out2 = quill_sync.replace_in_transcript("ai", "AI", "main aim ai")
        self.assertEqual(out2, "main aim AI")


class EndToEndSyncTests(unittest.TestCase):
    def test_sync_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "quill.db"
            out_dir = tmp_path / "vault"
            out_dir.mkdir()
            state_path = tmp_path / "state.json"

            start_ms = 1_795_528_855_797
            end_ms = start_ms + 60_000

            conn = create_test_db(db_path)
            conn.execute("INSERT INTO Contact (id, name) VALUES ('c1', 'Rahim Nathwani')")
            conn.execute(
                "INSERT INTO Setting (name, setting) VALUES ('obsidianVaultPath', ?)",
                (str(out_dir),),
            )
            # 1. Valid meeting >= 50 words
            conn.execute(
                """
                INSERT INTO Meeting (id, start, end, title, manualTitle, word_count, audio_transcript, transcript_meta)
                VALUES ('m1', ?, ?, 'Initial Title', 'Initial Title', 60, ?, 'complete')
                """,
                (start_ms, end_ms, make_transcript(60, "SPK-1")),
            )
            conn.execute(
                "INSERT INTO ContactMeeting (contact_id, speaker_id, meeting_id) VALUES ('c1', 'SPK-1', 'm1')"
            )
            # 2. Short meeting < 50 words -> skip
            conn.execute(
                """
                INSERT INTO Meeting (id, start, end, title, word_count, audio_transcript, transcript_meta)
                VALUES ('m_short', ?, ?, 'Short Test', 15, ?, 'complete')
                """,
                (start_ms + 10_000, end_ms, make_transcript(15, "SPK-1")),
            )
            # 3. Deleted meeting -> skip
            conn.execute(
                """
                INSERT INTO Meeting (id, start, end, title, word_count, audio_transcript, transcript_meta, deleteDate)
                VALUES ('m_del', ?, ?, 'Deleted', 60, ?, 'complete', 12345)
                """,
                (start_ms, end_ms, make_transcript(60, "SPK-1")),
            )
            # 4. In-progress (end IS NULL) -> skip
            conn.execute(
                """
                INSERT INTO Meeting (id, start, end, title, word_count, audio_transcript, transcript_meta)
                VALUES ('m_live', ?, NULL, 'Live', 60, ?, 'recording')
                """,
                (start_ms, make_transcript(60, "SPK-1")),
            )
            # 5 & 6. Two untitled meetings on same day -> collision disambiguation
            conn.execute(
                """
                INSERT INTO Meeting (id, start, end, title, word_count, audio_transcript, transcript_meta)
                VALUES ('m_u1', ?, ?, NULL, 55, ?, 'complete')
                """,
                (start_ms, end_ms, make_transcript(55, "SPK-1")),
            )
            conn.execute(
                """
                INSERT INTO Meeting (id, start, end, title, word_count, audio_transcript, transcript_meta)
                VALUES ('m_u2', ?, ?, NULL, 55, ?, 'complete')
                """,
                (start_ms + 120_000, end_ms + 120_000, make_transcript(55, "SPK-1")),
            )
            # 7. Pre-existing manual export to adopt, plus an unrelated file with colliding name
            conn.execute(
                """
                INSERT INTO Meeting (id, start, end, title, manualTitle, word_count, audio_transcript, transcript_meta)
                VALUES ('m_adopt', ?, ?, 'Manual Export', 'Manual Export', 52, ?, 'complete')
                """,
                (start_ms, end_ms, make_transcript(52, "SPK-2")),
            )
            conn.execute(
                """
                INSERT INTO Meeting (id, start, end, title, manualTitle, word_count, audio_transcript, transcript_meta)
                VALUES ('m_unrelated', ?, ?, 'Unrelated Note', 'Unrelated Note', 52, ?, 'complete')
                """,
                (start_ms, end_ms, make_transcript(52, "SPK-3")),
            )
            conn.commit()

            date_prefix = datetime.fromtimestamp(start_ms / 1000.0).strftime("%Y-%m-%d ")
            adopted_file = out_dir / f"{date_prefix}Manual-Export_.md"
            adopted_rendered = quill_sync.format_transcript_markdown(
                make_transcript(52, "SPK-2"), [], []
            )
            adopted_file.write_text(adopted_rendered, encoding="utf-8")

            unrelated_file = out_dir / f"{date_prefix}Unrelated-Note_.md"
            unrelated_file.write_text("Do not overwrite my custom note!", encoding="utf-8")

            stats1 = quill_sync.sync_meetings(db_path, None, state_path, min_words=50)
            self.assertEqual(stats1["created"], 4)
            self.assertEqual(stats1["adopted"], 1)
            self.assertEqual(stats1["skipped"], 1)

            # Unrelated file on disk must remain untouched
            self.assertEqual(unrelated_file.read_text(encoding="utf-8"), "Do not overwrite my custom note!")
            time_suffix = datetime.fromtimestamp(start_ms / 1000.0).strftime("%H%M")
            self.assertTrue((out_dir / f"{date_prefix}Unrelated-Note__{time_suffix}.md").exists() or
                            (out_dir / f"{date_prefix}Unrelated-Note_{time_suffix}.md").exists())

            # Both untitled meetings exist without overwriting each other
            self.assertTrue((out_dir / f"{date_prefix}meeting_.md").exists())
            t2 = datetime.fromtimestamp((start_ms + 120_000) / 1000.0).strftime("%H%M")
            self.assertTrue((out_dir / f"{date_prefix}meeting__{t2}.md").exists() or
                            (out_dir / f"{date_prefix}meeting_{t2}.md").exists())

            # Second run is a clean no-op
            stats2 = quill_sync.sync_meetings(db_path, None, state_path, min_words=50)
            self.assertEqual(stats2["created"], 0)
            self.assertEqual(stats2["updated"], 0)
            self.assertEqual(stats2["renamed"], 0)
            self.assertEqual(stats2["adopted"], 0)
            self.assertEqual(stats2["unchanged"], 5)

            # Update speaker label -> updates content in place
            conn.execute("UPDATE Contact SET name = 'Alice Example' WHERE id = 'c1'")
            conn.commit()
            stats3 = quill_sync.sync_meetings(db_path, None, state_path, min_words=50)
            self.assertEqual(stats3["updated"], 1)
            m1_path = out_dir / f"{date_prefix}Initial-Title_.md"
            self.assertIn("**Alice**", m1_path.read_text(encoding="utf-8"))

            # Rename meeting -> renames file and deletes old one
            conn.execute("UPDATE Meeting SET manualTitle = 'Renamed Title' WHERE id = 'm1'")
            conn.commit()
            stats4 = quill_sync.sync_meetings(db_path, None, state_path, min_words=50)
            self.assertEqual(stats4["renamed"], 1)
            self.assertFalse(m1_path.exists())
            self.assertTrue((out_dir / f"{date_prefix}Renamed-Title_.md").exists())
            conn.close()

    def _seed_one_meeting(self, tmp_path: Path) -> tuple[Path, Path, Path]:
        db_path = tmp_path / "quill.db"
        out_dir = tmp_path / "vault"
        out_dir.mkdir()
        state_path = tmp_path / "state" / "state.json"
        conn = create_test_db(db_path)
        start_ms = 1_795_528_855_797
        conn.execute(
            """
            INSERT INTO Meeting (id, start, end, title, manualTitle, word_count, audio_transcript, transcript_meta)
            VALUES ('m1', ?, ?, 'T', 'T', 60, ?, 'complete')
            """,
            (start_ms, start_ms + 60_000, make_transcript(60, None)),
        )
        conn.commit()
        conn.close()
        return db_path, out_dir, state_path

    def _run_main(self, db_path: Path, out_dir: Path, state_path: Path) -> tuple[int, str]:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = quill_sync.main(
                [
                    "--db-path", str(db_path),
                    "--output-dir", str(out_dir),
                    "--state-path", str(state_path),
                ]
            )
        return rc, buf.getvalue()

    def test_never_opens_live_db_and_ignores_its_locks(self):
        """Quill holding an exclusive lock must not stop us, and we must never open the live file."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path, out_dir, state_path = self._seed_one_meeting(Path(tmp))
            holder = sqlite3.connect(db_path, isolation_level=None)
            holder.execute("BEGIN EXCLUSIVE")
            real_connect = sqlite3.connect
            opened: list[str] = []

            def spy_connect(target, *a, **kw):
                opened.append(str(target))
                return real_connect(target, *a, **kw)

            try:
                with mock.patch.object(quill_sync, "is_recording", return_value=False), \
                        mock.patch.object(quill_sync.sqlite3, "connect", side_effect=spy_connect):
                    rc, out = self._run_main(db_path, out_dir, state_path)
            finally:
                holder.execute("ROLLBACK")
                holder.close()
            self.assertEqual(rc, 0)
            self.assertIn("sync complete: 1 created", out)
            self.assertTrue(opened)
            self.assertTrue(all(str(db_path) not in o for o in opened), opened)
            self.assertEqual(list(state_path.parent.glob(".snapshot-*")), [])

    def test_skips_when_quill_write_in_progress(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path, out_dir, state_path = self._seed_one_meeting(Path(tmp))
            db_path.with_name("quill.db-journal").write_bytes(b"x")
            with mock.patch.object(quill_sync, "is_recording", return_value=False), \
                    mock.patch.object(quill_sync.time, "sleep"):
                rc, out = self._run_main(db_path, out_dir, state_path)
            self.assertEqual(rc, 0)
            self.assertIn("writing to its database; skipping", out)
            self.assertEqual(list(out_dir.iterdir()), [])

    def test_skips_while_recording(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path, out_dir, state_path = self._seed_one_meeting(Path(tmp))
            with mock.patch.object(quill_sync, "is_recording", return_value=True), \
                    mock.patch.object(quill_sync, "snapshot_db") as snap:
                rc, out = self._run_main(db_path, out_dir, state_path)
            self.assertEqual(rc, 0)
            self.assertIn("recording; skipping", out)
            snap.assert_not_called()

    def test_snapshot_includes_uncheckpointed_wal(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "live.db"
            conn = sqlite3.connect(db_path)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA wal_autocheckpoint=0")
            conn.execute("CREATE TABLE t (v TEXT)")
            conn.execute("INSERT INTO t VALUES ('in-wal')")
            conn.commit()
            snap = quill_sync.snapshot_db(db_path, tmp_path / "snap")
            snap_conn = quill_sync.connect_snapshot(snap)
            self.assertEqual(snap_conn.execute("SELECT v FROM t").fetchone()[0], "in-wal")
            snap_conn.close()
            conn.close()


if __name__ == "__main__":
    unittest.main()
