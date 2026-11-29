"""Project-bound channel selection through real local registration and SQLite locks."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import pathlib
import sqlite3
import tempfile
import unittest

from agent_huddle.cli import Mailbox, create_configuration, load_configuration
from agent_huddle.team import team_join


class TeamTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.top = pathlib.Path(self.temp.name)
        self.workspace = self.top / "repo"
        self.workspace.mkdir()
        self.root = self.top / "mailbox #"
        create_configuration(self.root, "demo", ["builder", "reviewer"])
        Mailbox(self.root, load_configuration(self.root)).close()

    def bind(self, default=None, workspace=None, root=None):
        from agent_huddle.discovery import bind
        return bind(workspace or self.workspace, root or self.root, "demo", default, {"provider": "builder"})

    def join(self, role="provider", session="s", channel=None):
        return team_join(self.workspace, role, session, channel)

    def test_registered_default_alias_and_existing_session(self):
        self.bind("default")
        seat = self.join(channel="explicit")
        self.assertEqual((seat["project"], seat["root"], seat["identity"]), ("demo",str(self.root.resolve()),"builder-explicit"))
        self.assertEqual(self.join()["selection"], "existing")  # keep held seat, even when default differs
        with self.assertRaisesRegex(ValueError, "already holds"):
            self.join(channel="new")
        with self.assertRaisesRegex(ValueError, "already holds"):
            self.join(role="reviewer")
        self.assertEqual(self.join("reviewer", "s2")["identity"], "reviewer-default")
        with self.assertRaisesRegex(ValueError, "held"):
            self.join("reviewer", "s3")  # never try a different vacant channel

    def test_unambiguous_waiting_channel_and_ambiguity_listing(self):
        self.bind()
        with self.assertRaisesRegex(ValueError, "no vacant"):
            self.join()
        self.join("reviewer", "r1", "alpha")
        self.join("reviewer", "r2", "beta")
        with self.assertRaisesRegex(ValueError, "alpha.*beta"):
            self.join()
        self.join(session="other", channel="beta")
        self.assertEqual(self.join()["selection"], "waiting")
        self.assertEqual(self.join()["identity"], "builder-alpha")

    def test_occupied_channels_are_named_without_their_holder_sessions(self):
        self.bind()
        self.join("reviewer", "r1", "alpha")
        self.join(session="holder-SECRET-4c2e", channel="alpha")
        with self.assertRaisesRegex(ValueError, r'no vacant channel.*occupied channels: \["alpha"\]') as caught:
            self.join(session="late")
        self.assertNotIn("SECRET", str(caught.exception))
        self.join("reviewer", "r2", "beta")  # a vacant builder seat is still picked beside the occupied one
        seat = self.join(session="late")
        self.assertEqual((seat["identity"], seat["selection"]), ("builder-beta", "waiting"))

    def test_concurrent_sessions_compete_for_only_one_seat(self):
        self.bind()
        self.join("reviewer", "r", "active")
        def attempt(session):
            try:
                return self.join(session=session)["identity"]
            except ValueError:
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            answers = list(pool.map(attempt, ("s1", "s2")))
        self.assertEqual(answers.count("builder-active"), 1)
        self.assertEqual(answers.count(None), 1)

    def test_pinned_registration_does_not_rediscover_workspace(self):
        from agent_huddle.team import team_join_registration
        registration = self.bind("initial")
        # Saved startup descriptor remains authoritative even if it disappears.
        pathlib.Path(registration["team_file"]).unlink()
        self.assertEqual(team_join_registration(registration, "provider", "s", None)["identity"], "builder-initial")
        with self.assertRaises((ValueError, OSError)):
            self.join()

    def test_no_other_workspace_or_side_effects_on_failure(self):
        self.bind()
        path = self.root / "mailbox.sqlite3"
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("INSERT INTO messages VALUES (?,?,?,?,?,?,?,?,?,?)",
                       ("demo", "completed", "builder", "reviewer", None, "retained probe", 0, 1, "completed", 1))
        with self.assertRaises(ValueError):
            self.join("unknown")
        with self.assertRaises(ValueError):
            self.join()
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("SELECT body FROM messages").fetchone(), ("retained probe",))
            self.assertEqual(db.execute("SELECT count(*) FROM seats").fetchone(), (0,))
        # Unrelated registered projects must never be selected.
        unrelated = self.top / "unregistered"
        unrelated.mkdir()
        with self.assertRaises((ValueError, OSError)):
            team_join(unrelated, "builder", "session", "explicit")
        path.unlink()
        with self.assertRaises((ValueError, OSError, sqlite3.Error)):
            self.join(channel="explicit")
        self.assertFalse(path.exists())


if __name__ == "__main__":
    unittest.main()
