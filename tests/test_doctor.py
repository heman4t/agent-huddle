"""The diagnostics command inspects the current transport without consuming work."""
import json
import os
from pathlib import Path
from contextlib import closing
import sqlite3
import subprocess
import sys
import tempfile
import unittest

SOURCE_ROOT = Path(__file__).resolve().parents[1]


class DoctorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        # Characters a SQLite URI must escape; Windows allows no "?" in a file name.
        self.root = Path(self.tmp.name) / ("store #100%" if os.name == "nt" else "store #100%?")
        self.root.mkdir()
        (self.root / "config.json").write_text(json.dumps({
            "version": 1, "projects": {"demo": ["reader", "writer"]}}), encoding="utf-8")
        self.database = self.root / "mailbox.sqlite3"

    def inspect(self):
        from agent_huddle.diagnostics import doctor
        return doctor(self.root)

    def cli(self, command):
        return subprocess.run([sys.executable, "-B", str(SOURCE_ROOT / "huddle.py"),
                               "--root", str(self.root), command],
                              capture_output=True, text=True, timeout=10)

    def initialize(self):
        result = self.cli("init")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_readonly_cli_preserves_due_retention_and_private_identifiers(self):
        self.initialize()
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("INSERT INTO messages VALUES (?,?,?,?,?,?,?,?,?,?,?)", (
                "demo", "private-msg-id", "writer", "reader", None, "sensitive-message", 0, 1, "completed", 2,
                "handoff"))
            db.execute("INSERT INTO seats VALUES (?,?,?,?)", ("demo", "reader-room", "private-session-id", 1))
        db.close()
        before = self.database.read_bytes()
        result = self.cli("doctor")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(json.loads(result.stdout)["ready"])
        for secret in ("private-msg-id", "sensitive-message", "private-session-id"):
            self.assertNotIn(secret, result.stdout + result.stderr)
        self.assertEqual(self.database.read_bytes(), before)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["config.json", "mailbox.sqlite3"])

    def test_doctor_can_inspect_while_another_connection_holds_writer_reservation(self):
        self.initialize()
        writer = sqlite3.connect(self.database)
        try:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("INSERT INTO seats VALUES (?,?,?,?)", ("demo", "reader-draft", "draft", 0))
            self.assertTrue(self.inspect()["ready"])
        finally:
            writer.rollback()
            writer.close()

    def test_missing_database_is_not_created(self):
        with self.assertRaises((ValueError, FileNotFoundError, sqlite3.Error)):
            self.inspect()
        self.assertFalse(self.database.exists())

    def test_corrupt_database_is_not_replaced(self):
        self.database.write_bytes(b"this is not a SQLite database")
        with self.assertRaises((ValueError, sqlite3.DatabaseError)):
            self.inspect()
        self.assertEqual(self.database.read_bytes(), b"this is not a SQLite database")

    def test_healthy_non_huddle_sqlite_rejected(self):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("CREATE TABLE unrelated (n INTEGER)")
        db.close()
        with self.assertRaisesRegex(ValueError, "schema"):
            self.inspect()

    def test_unregistered_routing_configuration_rejected(self):
        self.initialize()
        (self.root / "config.json").write_text('{"version":2,"projects":{}}')
        with self.assertRaises(ValueError):
            self.inspect()

    def test_seat_uniqueness_cannot_be_missing_or_partial(self):
        self.initialize()
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("DROP TABLE seats")
            db.execute("""CREATE TABLE seats(project TEXT NOT NULL, identity TEXT NOT NULL,
                       session TEXT NOT NULL, joined_at REAL NOT NULL, PRIMARY KEY(project,identity))""")
            db.execute("CREATE UNIQUE INDEX incomplete ON seats(project,session) WHERE identity='rare'")
        db.close()
        with self.assertRaisesRegex(ValueError, "schema"):
            self.inspect()

    def test_adapter_seats_must_exist_and_go_with_their_seat(self):
        # Only a 0.5.0 store (no kind column) may lack the table; once present it must follow its seat row.
        self.initialize()
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("DROP TABLE adapter_seats")
        db.close()
        with self.assertRaisesRegex(ValueError, "missing table adapter_seats"):
            self.inspect()
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("""CREATE TABLE adapter_seats (
                project TEXT NOT NULL, identity TEXT NOT NULL, session TEXT NOT NULL, role TEXT NOT NULL,
                host TEXT NOT NULL, machine TEXT NOT NULL, last_seen REAL NOT NULL, locked INTEGER NOT NULL,
                PRIMARY KEY (project, identity))""")
        db.close()
        with self.assertRaisesRegex(ValueError, "adapter_seats has no seat reference"):
            self.inspect()

    def test_acknowledgments_may_lack_reply_id_only_beside_050_messages(self):
        # The upgrade that adds kind adds reply_id in the same transaction: kind without reply_id is refused.
        self.initialize()
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("DROP TABLE acknowledgments")
            db.execute("""CREATE TABLE acknowledgments (
                event_id INTEGER PRIMARY KEY, project TEXT NOT NULL, message_id TEXT NOT NULL, agent TEXT NOT NULL,
                state TEXT NOT NULL, at REAL NOT NULL,
                FOREIGN KEY (project, message_id) REFERENCES messages(project, message_id))""")
        db.close()
        with self.assertRaisesRegex(ValueError, "columns or primary key of acknowledgments"):
            self.inspect()

    def test_reports_fk_fault_without_exposing_orphan_contents(self):
        self.initialize()
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("PRAGMA foreign_keys=OFF")
            db.execute("INSERT INTO acknowledgments(project, message_id, agent, state, at) "
                       "VALUES('demo','private-orphan','reader','received',1)")
        db.close()
        with self.assertRaisesRegex(ValueError, "foreign key") as failure:
            self.inspect()
        self.assertNotIn("private-orphan", str(failure.exception))

    def test_wal_store_reports_created_sidecars_and_explains_readonly_directory(self):
        self.initialize()
        self.assertEqual(self.inspect()["sidecars_created"], [])
        with closing(sqlite3.connect(self.database)) as db:
            db.execute("PRAGMA journal_mode=WAL")
        sidecars = ["mailbox.sqlite3-shm", "mailbox.sqlite3-wal"]
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["config.json", "mailbox.sqlite3"])
        receipt = self.inspect()
        self.assertEqual((receipt["journal_mode"], receipt["sidecars_created"]), ("wal", sidecars))
        self.assertEqual(self.inspect()["sidecars_created"], [])  # already present this time
        if os.name != "posix" or os.geteuid() == 0:
            self.skipTest("a read-only directory needs a non-root POSIX account")
        for name in sidecars:
            (self.root / name).unlink()
        os.chmod(self.root, 0o500)
        self.addCleanup(os.chmod, self.root, 0o700)
        with self.assertRaisesRegex(ValueError, "WAL mode.*sidecar.*not writable"):
            self.inspect()
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["config.json", "mailbox.sqlite3"])

if __name__ == "__main__":
    unittest.main()
