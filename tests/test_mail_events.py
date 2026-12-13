"""Mailbox file hints use the OS and work across unrelated sender and receiver processes."""
from contextlib import closing
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from agent_huddle.mail_events import MailChanges


class MailChangesTests(unittest.TestCase):
    def test_subscribe_before_scan_preserves_a_commit_before_wait(self):
        for journal in ("delete", "wal"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                path = root / "mailbox.sqlite3"
                with closing(sqlite3.connect(path)) as db:
                    self.assertEqual(db.execute(f"PRAGMA journal_mode={journal}").fetchone(), (journal,))
                    db.execute("CREATE TABLE requests (message TEXT)")
                    with MailChanges(root) as changes:
                        self.assertEqual(db.execute("SELECT * FROM requests").fetchall(), [])
                        subprocess.run([sys.executable, "-c", 'import sqlite3, sys; db = sqlite3.connect(sys.argv[1]); '
                                        'db.execute("INSERT INTO requests VALUES (?)", ("value",)); db.commit()', str(path)],
                                       check=True, timeout=10)
                        self.assertTrue(changes.wait(2))
                        self.assertEqual(db.execute("SELECT * FROM requests").fetchall(), [("value",)])

    def test_idle_wait_is_interruptible_and_stays_stopped(self):
        with tempfile.TemporaryDirectory() as tmp, MailChanges(Path(tmp)) as changes:
            self.assertFalse(changes.wait(0.05))
            result = []
            thread = threading.Thread(target=lambda: result.append(changes.wait()), daemon=True)
            thread.start()
            try:
                thread.join(0.05)
                self.assertTrue(thread.is_alive())
            finally:
                changes.stop()
                thread.join(2)
            self.assertEqual(result, [False])
            self.assertFalse(changes.wait(1))

    def test_retry_delay_leaves_mail_pending_and_stop_interrupts_it(self):
        with tempfile.TemporaryDirectory() as tmp, MailChanges(Path(tmp)) as changes:
            (Path(tmp) / "mailbox.sqlite3").write_bytes(b"new mail")
            changes.wait_stop(0.05)
            self.assertTrue(changes.wait(1), "retry delay consumed the mail event")
            worker = threading.Thread(target=changes.wait_stop, args=(5,), daemon=True)
            worker.start()
            try:
                worker.join(0.05)
                self.assertTrue(worker.is_alive())
            finally:
                changes.stop()
                worker.join(2)
            self.assertFalse(worker.is_alive(), "stop did not interrupt the retry delay")

    def test_retry_delay_survives_an_early_kernel_timeout(self):
        with tempfile.TemporaryDirectory() as tmp, MailChanges(Path(tmp)) as changes:
            waits = []
            now = 0.0

            def early_timeout(millis):
                nonlocal now
                waits.append(millis)
                now += 0.0625 if len(waits) == 1 else millis / 1000
                return False

            with patch.object(changes, "_wait_stop", early_timeout), patch.object(time, "monotonic", lambda: now):
                changes.wait_stop(0.125)
            self.assertEqual(waits, [125, 63])

    # Windows NTFS stamps writes on a ~15.6 ms tick and Linux before 6.13 on a 4-10 ms one. Two small
    # rollback-journal commits there can leave the database with the same size and the same mtime. These
    # tests restamp a commit with the previous commit's own mtime, as such a clock would, so a filesystem
    # that rounds explicit times cannot break them. A longer TICK keeps a stalled test machine from
    # settling the snapshot before the restamped commit.
    def commit(self, db, path, value, *, stamp=None):
        db.execute("INSERT INTO requests VALUES (?)", (value,))
        db.commit()
        if stamp is not None:
            os.utime(path, ns=(stamp, stamp))
        info = path.stat()
        return info.st_size, info.st_mtime_ns

    def test_a_commit_in_the_same_timestamp_tick_as_the_last_scan_still_wakes(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(MailChanges, "TICK", 0.5):
            root = Path(tmp)
            path = root / "mailbox.sqlite3"
            with closing(sqlite3.connect(path)) as db:
                db.execute("CREATE TABLE requests (message TEXT)")
                scanned = self.commit(db, path, "scanned")
                with MailChanges(root) as changes:
                    self.assertEqual(self.commit(db, path, "new", stamp=scanned[1]), scanned)
                    self.assertTrue(changes.wait(2), "a same-tick commit left the receiver asleep")

    def test_a_same_tick_commit_after_a_wake_still_wakes(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(MailChanges, "TICK", 0.5):
            root = Path(tmp)
            path = root / "mailbox.sqlite3"
            with closing(sqlite3.connect(path)) as db:
                db.execute("CREATE TABLE requests (message TEXT)")
                self.commit(db, path, "old", stamp=time.time_ns() - 3600 * 10**9)  # settled at subscribe
                with MailChanges(root) as changes:
                    first = self.commit(db, path, "first")
                    self.assertTrue(changes.wait(2))
                    self.assertEqual(self.commit(db, path, "second", stamp=first[1]), first)
                    self.assertTrue(changes.wait(2), "a same-tick commit after a wake left the receiver asleep")

    # HFS+, FAT and ext3 stamp whole seconds, so their snapshots stay ambiguous for COARSE_TICK. These tests stamp
    # the database at the current whole second and set COARSE_TICK to control the remaining wait.
    def settles_in(self, second, seconds):
        return patch.object(MailChanges, "COARSE_TICK", (time.time_ns() - second) / 1e9 + seconds)

    def whole_second_wal(self, root):
        path = root / "mailbox.sqlite3"
        with closing(sqlite3.connect(path)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE requests (message TEXT)")
            db.execute("INSERT INTO requests VALUES ('old')")
            db.commit()
        second = time.time_ns() // 10**9 * 10**9
        os.utime(path, ns=(second, second))
        return path, second

    def scan(self, path):
        # A new connection makes and removes its own empty WAL sidecars: hints that leave the snapshot as it was.
        with closing(sqlite3.connect(path)) as reader:
            reader.execute("BEGIN IMMEDIATE")
            rows = reader.execute("SELECT * FROM requests").fetchall()
            reader.execute("COMMIT")
        return rows

    def test_a_same_second_commit_on_a_whole_second_filesystem_still_wakes(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(MailChanges, "TICK", 1e-9):
            root = Path(tmp)
            path = root / "mailbox.sqlite3"
            with closing(sqlite3.connect(path)) as db:
                db.execute("CREATE TABLE requests (message TEXT)")
                second = time.time_ns() // 10**9 * 10**9
                scanned = self.commit(db, path, "scanned", stamp=second)
                with self.settles_in(second, 0.3), MailChanges(root) as changes:
                    self.assertEqual(self.commit(db, path, "new", stamp=second), scanned)
                    self.assertTrue(changes.wait(3), "a same-second commit left the receiver asleep")

    def test_whole_second_stamps_cost_one_rescan_however_often_a_reader_hints(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, second = self.whole_second_wal(Path(tmp))
            with self.settles_in(second, 0.5), MailChanges(Path(tmp)) as changes:
                self.scan(path)
                scans = 0
                while changes.wait(1):
                    scans += 1
                    self.scan(path)
                    self.assertLessEqual(scans, 2, "a reader's own sidecar hints kept it rescanning")
                self.assertGreaterEqual(scans, 1, "an ambiguous whole-second snapshot was never rescanned")

    def test_a_change_ends_a_whole_second_wait_at_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, second = self.whole_second_wal(Path(tmp))

            def send():
                with closing(sqlite3.connect(path)) as db:
                    # Force a different size even on a filesystem without subsecond timestamps.
                    db.execute("INSERT INTO requests VALUES (zeroblob(131072))")
                    db.commit()

            with self.settles_in(second, 30), MailChanges(Path(tmp)) as changes:
                self.scan(path)
                sender = threading.Timer(0.2, send)
                started = time.monotonic()
                sender.start()
                try:
                    while len(self.scan(path)) < 2:
                        self.assertTrue(changes.wait(10))
                finally:
                    sender.join(5)
                self.assertLess(time.monotonic() - started, 5, "a new commit waited for the snapshot to settle")

    def test_a_whole_second_wait_ends_at_the_callers_deadline(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, second = self.whole_second_wal(Path(tmp))
            with self.settles_in(second, 30), MailChanges(Path(tmp)) as changes:
                self.scan(path)
                started = time.monotonic()
                self.assertTrue(changes.wait(0.3), "an ambiguous snapshot needs one rescan before the caller gives up")
                self.assertLess(time.monotonic() - started, 5)

    def test_continuous_identical_hints_cannot_extend_either_deadline(self):
        for timeout, expected in ((0.25, 0.25), (None, 0.5)):
            with self.subTest(timeout=timeout), tempfile.TemporaryDirectory() as tmp, MailChanges(Path(tmp)) as changes:
                now = 0.0
                changes._settled, changes._coarse = False, 0.5

                def busy(remaining):
                    nonlocal now
                    if remaining is not None:
                        self.assertGreater(remaining, 0, "kept polling active hints past the deadline")
                    now += 0.125
                    return True

                with patch.object(time, "monotonic", lambda: now), patch.object(changes, "_wait", busy):
                    self.assertTrue(changes.wait(timeout))
                self.assertEqual(now, expected)

    def test_stop_ends_a_whole_second_wait(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, second = self.whole_second_wal(Path(tmp))
            with self.settles_in(second, 30), MailChanges(Path(tmp)) as changes:
                self.scan(path)
                result = []
                waiter = threading.Thread(target=lambda: result.append(changes.wait(20)), daemon=True)
                waiter.start()
                try:
                    waiter.join(0.2)
                    self.assertTrue(waiter.is_alive(), "the ambiguous snapshot was rescanned before it settled")
                finally:
                    changes.stop()
                    waiter.join(5)
                self.assertEqual(result, [False])

    def test_a_wal_readers_own_sidecars_cost_one_extra_scan_per_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "mailbox.sqlite3"
            with closing(sqlite3.connect(path)) as db:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("CREATE TABLE requests (message TEXT)")
            time.sleep(2 * MailChanges.TICK)
            with MailChanges(root) as changes:
                with closing(sqlite3.connect(path)) as db:
                    db.execute("INSERT INTO requests VALUES ('new')")
                    db.commit()
                scans = 0
                while changes.wait(MailChanges.COARSE_TICK + 0.5):
                    scans += 1
                    with closing(sqlite3.connect(path)) as reader:  # a new connection makes its own sidecars
                        reader.execute("BEGIN IMMEDIATE")
                        reader.execute("SELECT * FROM requests").fetchall()
                        reader.execute("COMMIT")
                    self.assertLessEqual(scans, 3, "a reader's own sidecar hints kept it scanning")
                self.assertGreaterEqual(scans, 1)

    def test_reader_generated_hints_in_a_fresh_tick_do_not_trigger_a_rescan_loop(self):
        with tempfile.TemporaryDirectory() as tmp, MailChanges(Path(tmp)) as changes:
            # Model fine timestamps even on a filesystem that only records whole seconds.
            files = [("mailbox.sqlite3", 1, 1, 5, 1)]
            with patch.object(time, "time_ns", return_value=1):
                changes._take(files)
            with patch.object(changes, "_files", return_value=files), \
                    patch.object(changes, "_wait", side_effect=[True, True, False]):
                self.assertTrue(changes.wait(1))
                self.assertFalse(changes.wait(1))

    def test_an_ambiguous_hint_respects_the_deadline_and_stop(self):
        with tempfile.TemporaryDirectory() as tmp, MailChanges(Path(tmp)) as changes:
            with patch.object(changes, "_wait", return_value=True):
                changes._settled = False
                with patch.object(changes, "_wait_stop", wraps=changes._wait_stop) as wait:
                    self.assertTrue(changes.wait(0))
                    wait.assert_called_once_with(0)
                changes._settled = False
                changes.stop()
                self.assertFalse(changes.wait(1))

    def test_directory_noise_and_empty_wal_sidecars_do_not_wake_receiver(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "mailbox.sqlite3"
            with closing(sqlite3.connect(path)) as db:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("CREATE TABLE requests (id INTEGER)")
            old = time.time_ns() - 60 * 10**9
            os.utime(path, ns=(old, old))  # Subscribe after the timestamp has settled on either clock.
            with MailChanges(root) as changes:
                note = root / "unrelated.log"
                note.touch()
                note.unlink()
                with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as reader:
                    reader.execute("SELECT * FROM requests").fetchall()
                self.assertFalse(changes.wait(.1))

    @unittest.skipUnless(os.name == "posix", "POSIX record locks can be released by an unrelated close")
    def test_closing_file_watches_cannot_drop_an_existing_sqlite_writer_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "mailbox.sqlite3"
            with closing(sqlite3.connect(path)) as db:
                db.execute("CREATE TABLE requests (id INTEGER)")
                db.execute("BEGIN IMMEDIATE")
                with MailChanges(root):
                    pass
                script = ("import sqlite3, sys\ndb = sqlite3.connect(sys.argv[1], timeout=0)\n"
                          "try: db.execute('BEGIN IMMEDIATE')\n"
                          "except sqlite3.OperationalError as e: assert 'locked' in str(e)\n"
                          "else: raise RuntimeError('writer lock lost')")
                subprocess.run([sys.executable, "-c", script, str(path)], check=True, timeout=10)

    def test_separate_process_writes_while_receiver_sleeps_in_existing_wal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "mailbox.sqlite3"
            with closing(sqlite3.connect(path)) as keeper:
                keeper.execute("PRAGMA journal_mode=WAL")
                keeper.execute("CREATE TABLE requests (id INTEGER)")
                with MailChanges(root) as changes:
                    script = ('import sqlite3, sys, time; db=sqlite3.connect(sys.argv[1]); '
                              'time.sleep(.25); db.execute("INSERT INTO requests VALUES (17)"); db.commit(); '
                              'time.sleep(.25)')
                    with subprocess.Popen([sys.executable, "-c", script, str(path)]) as proc:
                        deadline = time.monotonic() + 5
                        while True:
                            self.assertTrue(changes.wait(max(0, deadline - time.monotonic())))
                            # Filesystem hints can precede publication of a WAL transaction. A claim
                            # takes the write lock, serializing it with the sender's commit.
                            keeper.execute("BEGIN IMMEDIATE")
                            found = keeper.execute("SELECT * FROM requests").fetchall()
                            keeper.rollback()
                            if found:
                                break
                        self.assertEqual(found, [(17,)])
                        self.assertEqual(proc.wait(timeout=5), 0)
