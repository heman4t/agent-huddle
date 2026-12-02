"""The lease hook of a team join and the after-commit callback of a team leave, in disposable SQLite stores.

team_join_registration(..., lease_claim=claim) calls claim(db, project, role, identity, previous_session,
requested_session, on_rollback) inside the join's BEGIN IMMEDIATE transaction. A callback registers a newly taken
lease's close with on_rollback(close) at once; the join discards that cleanup after its COMMIT and runs it once on any
exception, including a failed COMMIT. team_leave_registration(..., after_commit=release) calls release() only after
the leave commits.
"""
from contextlib import closing
import inspect
from pathlib import Path
import sqlite3
import tempfile
from threading import Lock
import unittest

from agent_huddle import team
from agent_huddle.cli import Mailbox, create_configuration, load_configuration
from agent_huddle.discovery import bind


class ClaimHookTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        top = Path(temp.name).resolve()
        workspace = top / "work"
        workspace.mkdir()
        self.root = top / "mail"
        create_configuration(self.root, "demo", ["builder", "reviewer"])
        Mailbox(self.root, load_configuration(self.root)).close()
        self.reg = bind(workspace, self.root, "demo", "work", {})
        self.db_path = self.root / "mailbox.sqlite3"
        with closing(self.observer()) as db, db:
            db.execute("CREATE TABLE test_parents (id INTEGER PRIMARY KEY)")
            db.execute("""CREATE TABLE test_effects (
                note TEXT, parent INTEGER REFERENCES test_parents(id) DEFERRABLE INITIALLY DEFERRED)""")

    def observer(self):
        # timeout=0 makes independent writer availability an observation, with no timed sleeps.
        return sqlite3.connect(self.db_path.as_uri() + "?mode=rw", uri=True, timeout=0)

    def owner(self, db):
        return db.execute("SELECT session FROM seats WHERE project='demo' AND identity='builder-work'").fetchone()

    def join(self, claim=None, session="session-a"):
        if claim is None:
            return team.team_join_registration(self.reg, "builder", session, "work")
        self.assertIn("lease_claim", inspect.signature(team.team_join_registration).parameters,
                      "team_join_registration has no lease_claim hook")
        return team.team_join_registration(self.reg, "builder", session, "work", lease_claim=claim)

    def leave(self, after_commit, session="session-a"):
        impl = getattr(team, "team_leave_registration", None)
        self.assertIsNotNone(impl, "team has no leave transaction with an after_commit callback")
        return impl(self.reg, "builder", session, "work", after_commit=after_commit)

    def test_hook_rejection_rolls_back_writes_and_unlocks_its_new_handle(self):
        lock = Lock()
        events = []

        class Declined(Exception):
            pass

        def claim(db, project, role, identity, previous, requested, on_rollback):
            self.assertEqual((project, role, identity, previous, requested),
                             ("demo", "builder", "builder-work", None, "session-a"))
            self.assertTrue(db.in_transaction)
            with closing(self.observer()) as other:
                # The join already owns the write lock, even before the callback's first write.
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    other.execute("BEGIN IMMEDIATE")
                self.assertIsNone(self.owner(other))
            self.assertTrue(lock.acquire(blocking=False))
            def release():
                events.append("released")
                lock.release()
            on_rollback(release)
            db.execute("INSERT INTO test_effects VALUES ('uncommitted', NULL)")
            raise Declined("fixture refusal after acquisition")

        with self.assertRaises(Declined):
            self.join(claim)
        self.assertEqual(events, ["released"])
        self.assertFalse(lock.locked())
        with closing(self.observer()) as db:
            db.execute("BEGIN IMMEDIATE")
            self.assertIsNone(self.owner(db))
            self.assertEqual(db.execute("SELECT note FROM test_effects").fetchall(), [])

    def test_commit_failure_releases_new_handle_and_immediate_retry_can_commit(self):
        lock = Lock()
        entered = []
        def claim(db, project, role, identity, previous, requested, on_rollback):
            self.assertTrue(lock.acquire(blocking=False))
            on_rollback(lock.release)
            # SQLite accepts this statement; only COMMIT rejects the first invocation's missing parent.
            db.execute("INSERT INTO test_effects VALUES (?, ?)",
                       ("lease", 123 if not entered else None))
            entered.append(identity)

        with self.assertRaisesRegex(sqlite3.IntegrityError, "FOREIGN KEY"):
            self.join(claim)
        self.assertEqual(entered, ["builder-work"])
        self.assertFalse(lock.locked())
        with closing(self.observer()) as db:
            self.assertIsNone(self.owner(db))
            self.assertEqual(db.execute("SELECT note FROM test_effects").fetchall(), [])
        self.join(claim)
        self.assertTrue(lock.locked(), "a committed join must keep its lease")
        with closing(self.observer()) as db:
            self.assertEqual(self.owner(db), ("session-a",))
            self.assertEqual(db.execute("SELECT note FROM test_effects").fetchall(), [("lease",)])
        lock.release()

    def test_a_rejoin_shows_its_own_session_as_the_previous_holder(self):
        self.join()
        calls = []
        result = self.join(lambda db, *rest: calls.append(rest[:5]))
        self.assertEqual(result["status"], "already_joined")
        self.assertEqual(calls, [("demo", "builder", "builder-work", "session-a", "session-a")])

    def test_another_holder_keeps_the_seat_unless_the_callback_removes_its_row(self):
        self.join(session="session-old")
        events = []
        def keep(db, project, role, identity, previous, requested, on_rollback):
            events.append((previous, requested))
            on_rollback(lambda: events.append("released"))
        with self.assertRaisesRegex(ValueError, "builder-work is held by another session"):
            self.join(keep)
        self.assertEqual(events, [("session-old", "session-a"), "released"])
        with closing(self.observer()) as db:
            self.assertEqual(self.owner(db), ("session-old",))

        def evict(db, project, role, identity, previous, requested, on_rollback):
            db.execute("DELETE FROM seats WHERE project=? AND identity=? AND session=?", (project, identity, previous))
        self.assertEqual(self.join(evict)["status"], "joined")
        with closing(self.observer()) as db:
            self.assertEqual(self.owner(db), ("session-a",))

    def test_a_reclaimable_seat_counts_as_vacant_in_the_channel_choice(self):
        self.join(session="session-old")
        undefaulted = {**self.reg, "default_channel": None}  # so the choice looks at the waiting seats
        asked = []

        def reclaimable(db, project, role, identity):
            self.assertTrue(db.in_transaction)
            asked.append((project, role, identity))
            return answer

        def evict(db, project, role, identity, previous, requested, on_rollback):
            db.execute("DELETE FROM seats WHERE project=? AND identity=? AND session=?", (project, identity, previous))

        answer = False
        with self.assertRaisesRegex(ValueError, "no vacant channel"):
            team.team_join_registration(undefaulted, "builder", "session-a", None, lease_claim=evict,
                                        reclaimable=reclaimable)
        answer = True
        joined = team.team_join_registration(undefaulted, "builder", "session-a", None, lease_claim=evict,
                                             reclaimable=reclaimable)
        self.assertEqual((joined["selection"], joined["identity"]), ("waiting", "builder-work"))
        self.assertEqual(asked, [("demo", "builder", "builder-work")] * 2)
        with closing(self.observer()) as db:
            self.assertEqual(self.owner(db), ("session-a",))

    def test_leave_callback_observes_committed_absence_and_available_writer(self):
        self.join()
        seen = []
        def release():
            with closing(self.observer()) as other:
                # Both observations must succeed inside the callback, before leave() returns.
                other.execute("BEGIN IMMEDIATE")
                seen.append(self.owner(other))
        self.assertEqual(self.leave(release), {"identity": "builder-work", "left": True})
        self.assertEqual(seen, [None])

    def test_failed_leave_commit_keeps_both_seat_and_handle(self):
        self.join()
        lock = Lock()
        lock.acquire()
        with closing(self.observer()) as db, db:
            db.execute("""CREATE TRIGGER test_leave_commit AFTER DELETE ON seats BEGIN
                INSERT INTO test_effects VALUES ('leave', 123); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "FOREIGN KEY"):
            self.leave(lock.release)
        self.assertTrue(lock.locked())
        with closing(self.observer()) as db:
            self.assertEqual(self.owner(db), ("session-a",))
            self.assertEqual(db.execute("SELECT note FROM test_effects").fetchall(), [])
        lock.release()

    def test_a_refused_leave_calls_nothing(self):
        self.join()
        called = []
        with self.assertRaisesRegex(ValueError, "only the current holder can leave"):
            self.leave(lambda: called.append(True), session="session-b")
        with self.assertRaisesRegex(ValueError, "unknown base role"):
            team.team_leave_registration(self.reg, "nobody", "session-a", "work", after_commit=lambda: called.append(1))
        self.assertEqual(called, [])
        with closing(self.observer()) as db:
            self.assertEqual(self.owner(db), ("session-a",))


if __name__ == "__main__":
    unittest.main()
