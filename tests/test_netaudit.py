"""Check durable send origins, per-machine allowances and cross-database audit recovery."""
from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from agent_huddle import netaudit
from agent_huddle.cli import Mailbox
from agent_huddle.grants import PairingStore
from agent_huddle.mailbox_ops import _ExistingMailbox
from agent_huddle.netapi import WireError


class SendAuditTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.routes = {project: {"builder", "reviewer"} for project in ("one", "two")}
        Mailbox(self.root, self.routes).close()
        self.mailbox = self.root / "mailbox.sqlite3"
        self.store = PairingStore(self.root / "network.sqlite3")
        self.store.initialize()
        self.machine = "a" * 32
        self.other = "b" * 32

    @contextmanager
    def transaction(self):
        with closing(sqlite3.connect(self.mailbox)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            yield db

    def send(self, db, message_id, *, machine, project="one", body="private fixture é"):
        sender = dict(project=project, message_id=message_id, machine_id=machine)
        if machine is not None:
            netaudit.prepare_send(db, **sender)
        args = SimpleNamespace(project=project, id=message_id, sender="builder", recipient="reviewer", session=None,
                               reply_to=None, ttl=None, kind=None, complete=False, body=body)
        message, _ = _ExistingMailbox(db, self.routes).send(args)
        if machine is not None:
            netaudit.record_send(db, **sender, size=len(body.encode()), created_at=message.created_at)
        return message

    def test_origin_distinguishes_local_and_remote_ids_across_projects_and_survives_rollback(self):
        with self.transaction() as db:
            self.send(db, "local", machine=None)
            self.assertIsNone(netaudit.origin(db, "one", "local"))
            self.send(db, "one-id", machine=self.machine)
            self.send(db, "one-id", machine=self.other, project="two")
        with self.assertRaisesRegex(RuntimeError, "leave transaction"):
            with self.transaction() as db:
                self.send(db, "rolled-back", machine=self.machine)
                raise RuntimeError("leave transaction")
        with self.transaction() as db:
            self.assertIsNone(netaudit.origin(db, "one", "rolled-back"))
            self.assertIsNone(db.execute("SELECT 1 FROM messages WHERE message_id='rolled-back'").fetchone())
            self.assertEqual(netaudit.origin(db, "one", "one-id"), self.machine)
            self.assertEqual(netaudit.origin(db, "two", "one-id"), self.other)
            for message in ("local", "one-id"):
                with self.assertRaises(WireError) as refused:
                    self.send(db, message, machine=self.other)
                self.assertEqual(refused.exception.status, 403)
            self.assertIsNone(netaudit.origin(db, "one", "local"))

    def test_rolling_minute_counts_new_messages_across_projects_but_retry_and_other_machine_still_work(self):
        with self.transaction() as db, patch("time.time", return_value=100):
            for index in range(60):
                self.send(db, f"minute-{index}", project=("one", "two")[index % 2], machine=self.machine)
            self.send(db, "minute-0", machine=self.machine)
            self.send(db, "other-machine", machine=self.other)
            with self.assertRaises(WireError) as refused:
                self.send(db, "over-limit", machine=self.machine)
            self.assertEqual(refused.exception.status, 429)
        with self.transaction() as db, patch("time.time", return_value=160):
            self.send(db, "over-limit", machine=self.machine)

    def test_rolling_day_allows_one_thousand_and_reopens_at_the_boundary(self):
        with self.transaction() as db:
            for index in range(1000):
                with patch("time.time", return_value=100 + index * 2):
                    self.send(db, f"daily-{index}", machine=self.machine)
            with patch("time.time", return_value=86499), self.assertRaises(WireError) as refused:
                self.send(db, "new", machine=self.machine)
            self.assertEqual(refused.exception.status, 429)
            with patch("time.time", return_value=86500):
                self.send(db, "new", machine=self.machine)
        netaudit.flush_audit(self.store)
        with closing(sqlite3.connect(self.store.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM send_audit").fetchone(), (1001,))

    def test_wal_replays_after_a_committed_mirror_without_duplicate_or_private_data(self):
        for path in (self.mailbox, self.store.path):
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
        with self.transaction() as db:
            msg = self.send(db, "network-id", machine=self.machine)
        real_connection = self.store._connection
        attempts = 0

        @contextmanager
        def fail_after_network_commit(**options):
            nonlocal attempts
            attempts += 1
            if attempts == 2:
                raise WireError(503, "delayed mailbox update")
            with real_connection(**options) as db:
                yield db

        with patch.object(self.store, "_connection", fail_after_network_commit), self.assertRaises(WireError):
            netaudit.flush_audit(self.store)
        with closing(sqlite3.connect(self.store.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM send_audit").fetchone(), (1,))
        netaudit.flush_audit(self.store)
        netaudit.flush_audit(self.store)
        with closing(sqlite3.connect(self.store.path)) as db:
            self.assertEqual([r[1] for r in db.execute("PRAGMA table_info(send_audit)")],
                             ["project", "message_id", "machine", "size", "at"])
            self.assertEqual(db.execute("SELECT * FROM send_audit").fetchall(),
                             [("one", "network-id", self.machine, len(msg.body.encode()), msg.created_at)])
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(), ("wal",))
        with self.transaction() as db:
            self.assertEqual(netaudit.origin(db, "one", "network-id"), self.machine)

    def test_legacy_origin_reads_create_nothing_and_empty_mirror_leaves_stores_alone(self):
        before = self.mailbox.read_bytes(), self.store.path.read_bytes()
        with closing(sqlite3.connect(self.mailbox.as_uri() + "?mode=ro", uri=True)) as db:
            self.assertIsNone(netaudit.origin(db, "one", "unknown"))
        netaudit.flush_audit(self.store)
        self.assertEqual((self.mailbox.read_bytes(), self.store.path.read_bytes()), before)
        missing = PairingStore(self.root / "absent" / "network.sqlite3")
        netaudit.flush_audit(missing)
        self.assertFalse(missing.path.parent.exists())

    def test_unavailable_or_inconsistent_mirror_keeps_the_canonical_origin_pending(self):
        with self.transaction() as db:
            self.send(db, "first", machine=self.machine)
        netaudit.flush_audit(self.store)
        with self.transaction() as db:
            msg = self.send(db, "next", machine=self.machine)
        saved = self.store.path.with_name("offline.sqlite3")
        self.store.path.rename(saved)
        with self.assertRaises(WireError):
            netaudit.flush_audit(self.store)
        self.assertFalse(self.store.path.exists())
        self.assertTrue(saved.exists())
        saved.rename(self.store.path)
        with closing(sqlite3.connect(self.store.path)) as db, db:
            db.execute("INSERT INTO send_audit VALUES('one','next',?,1,0)", (self.other,))
        with self.assertRaises(WireError) as failure:
            netaudit.flush_audit(self.store)
        self.assertEqual((failure.exception.status, str(failure.exception)), (500, "send audit mismatch"))
        with self.transaction() as db:
            self.assertEqual(netaudit.origin(db, "one", "next"), self.machine)
        with closing(sqlite3.connect(self.store.path)) as db, db:
            self.assertEqual(db.execute("SELECT machine FROM send_audit WHERE message_id='next'").fetchone(),
                             (self.other,))
            db.execute("DELETE FROM send_audit WHERE message_id='next'")
        netaudit.flush_audit(self.store)
        with closing(sqlite3.connect(self.store.path)) as db:
            self.assertEqual(db.execute("SELECT machine,size,at FROM send_audit WHERE message_id='next'").fetchone(),
                             (self.machine, len(msg.body.encode()), msg.created_at))
