"""Exercise a live SQLite writer and a fresh, independently usable snapshot."""
from contextlib import ExitStack, closing, contextmanager, nullcontext
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from agent_huddle import snapshot
from agent_huddle.cli import Mailbox, load_configuration


def lenient(query):
    """A Path query as Python 3.14 has it: False for any OSError, not only for a missing file."""
    def answer(path, *args, **kwargs):
        try:
            return query(path, *args, **kwargs)
        except OSError:
            return False
    return answer


@contextmanager
def pathlib_from_314():
    with ExitStack() as stack:
        for name in ("exists", "is_dir", "is_file", "is_symlink"):
            stack.enter_context(patch.object(Path, name, lenient(getattr(Path, name))))
        yield


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / "source #1"
        self.root.mkdir()
        (self.root / "config.json").write_text(
            json.dumps({"version": 1, "projects": {"demo": ["one", "two"]}}), encoding="utf-8")
        mailbox = Mailbox(self.root, load_configuration(self.root))
        mailbox.close()
        self.out = self.base / "snapshot"
        self.source_db = self.root / "mailbox.sqlite3"

    @staticmethod
    def insert(db, ident):
        db.execute("INSERT INTO messages VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                   ("demo", ident, "one", "two", None, "private body", 0, 1, "completed", 0, "handoff"))

    def test_snapshot_restores_committed_rows_without_retention_or_private_metadata(self):
        with closing(sqlite3.connect(self.source_db)) as source:
            source.execute("PRAGMA journal_mode=WAL")
            self.insert(source, "committed")
            source.execute("INSERT INTO seats VALUES('demo','one-room','private-session',0)")
            source.commit()
            source.execute("BEGIN IMMEDIATE")
            self.insert(source, "pending")
            receipt = snapshot.backup(self.root, self.out)
            source.rollback()
            self.assertEqual(source.execute("SELECT body FROM messages").fetchall(), [("private body",)])
        self.assertTrue(receipt["verified"])
        self.assertNotIn("private body", json.dumps(receipt))
        self.assertNotIn("private-session", json.dumps(receipt))
        self.assertEqual(sorted(x.name for x in self.out.iterdir()), ["config.json", "mailbox.sqlite3"])
        self.assertEqual((self.out / "config.json").read_bytes(), (self.root / "config.json").read_bytes())
        if os.name == "posix":
            for path in (self.out, self.out / "config.json", self.out / "mailbox.sqlite3"):
                self.assertEqual(path.stat().st_mode & 0o077, 0)
        # Restore to an independent root; later writes to the source are invisible there.
        import shutil
        restored = self.base / "restored"
        shutil.copytree(self.out, restored)
        with closing(sqlite3.connect(restored / "mailbox.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT message_id, body FROM messages").fetchall(),
                             [("committed", "private body")])
            self.assertEqual(db.execute("SELECT session FROM seats").fetchone(), ("private-session",))
        mailbox = Mailbox(restored, load_configuration(restored))
        mailbox.close()  # A restore, unlike backup itself, runs normal retention.
        with closing(sqlite3.connect(self.source_db)) as source:
            self.assertEqual(source.execute("SELECT body FROM messages").fetchone(), ("private body",))

    def test_rejects_overlaps_and_existing_destination(self):
        self.out.mkdir()
        marker = self.out / "user-data"
        marker.write_text("keep")
        for target in (self.root, self.root / "nested", self.base, self.out, marker):
            with self.subTest(target=target), self.assertRaises((ValueError, OSError)):
                snapshot.backup(self.root, target)
        self.assertEqual(marker.read_text(), "keep")
        self.assertFalse((self.root / "nested").exists())

    def test_letter_case_cannot_place_the_snapshot_inside_the_mailbox(self):
        alias = self.base / self.root.name.upper()
        if not alias.exists():
            self.skipTest("needs a case-insensitive filesystem")
        for root, out in ((self.root, alias / "snap"), (alias, self.root / "snap")):
            with self.subTest(root=root, out=out), self.assertRaisesRegex(ValueError, "non-overlapping"):
                snapshot.backup(root, out)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["config.json", "mailbox.sqlite3"])

    def test_exclusive_lock_has_a_bounded_failure(self):
        import time
        with closing(sqlite3.connect(self.source_db)) as source:
            source.execute("BEGIN EXCLUSIVE")
            start = time.monotonic()
            with patch.object(snapshot, "_TIME_LIMIT", 0.2), self.assertRaises(TimeoutError):
                snapshot.backup(self.root, self.out)
            self.assertLess(time.monotonic() - start, 5)
        self.assertFalse(self.out.exists())

    def test_changed_config_or_invalid_schema_is_not_a_finished_snapshot(self):
        config = self.root / "config.json"
        old = config.read_bytes()
        original = snapshot.doctor

        def change_routing(out):
            result = original(out)
            config.write_bytes(old + b"\n")
            return result

        with patch.object(snapshot, "doctor", change_routing), self.assertRaisesRegex(ValueError, "config"):
            snapshot.backup(self.root, self.out)
        self.assertFalse(self.out.exists())
        with closing(sqlite3.connect(self.source_db)) as source:
            source.execute("DROP TABLE seats")
        with self.assertRaisesRegex(ValueError, "schema"):
            snapshot.backup(self.root, self.out)
        self.assertFalse(self.out.exists())

    def test_wal_source_reports_created_sidecars_and_explains_readonly_directory(self):
        with closing(sqlite3.connect(self.source_db)) as source:
            source.execute("PRAGMA journal_mode=WAL")
        sidecars = ["mailbox.sqlite3-shm", "mailbox.sqlite3-wal"]
        self.assertEqual(snapshot.backup(self.root, self.out)["source_sidecars_created"], sidecars)
        if os.name != "posix" or os.geteuid() == 0:
            self.skipTest("a read-only directory needs a non-root POSIX account")
        for name in sidecars:
            (self.root / name).unlink()
        os.chmod(self.root, 0o500)
        self.addCleanup(os.chmod, self.root, 0o700)
        second = self.base / "second"
        with self.assertRaisesRegex(ValueError, "WAL mode.*sidecar.*not writable"):
            snapshot.backup(self.root, second)
        self.assertFalse(second.exists())
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["config.json", "mailbox.sqlite3"])

    def test_a_destination_that_cannot_be_examined_is_the_error_on_every_python(self):
        # From Python 3.14 Path.is_symlink() answers False for a permission error, so the run went on to the source.
        if os.name != "posix" or os.geteuid() == 0:
            self.skipTest("an unsearchable directory needs a non-root POSIX account")
        self.source_db.unlink()
        locked = self.base / "locked"
        locked.mkdir()
        os.chmod(locked, 0)
        self.addCleanup(os.chmod, locked, 0o700)
        for emulate in (nullcontext, pathlib_from_314):
            with self.subTest(emulate=emulate.__name__), emulate():
                with self.assertRaises(PermissionError):
                    snapshot.backup(self.root, locked / "snapshot")

    def test_absent_source_database_does_not_get_created(self):
        self.source_db.unlink()
        with self.assertRaises((ValueError, OSError, sqlite3.Error)):
            snapshot.backup(self.root, self.out)
        self.assertFalse(self.source_db.exists())
        self.assertFalse(self.out.exists())


if __name__ == "__main__":
    unittest.main()
