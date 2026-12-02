"""The mailbox operations both MCP adapters share, run on a disposable store without the MCP SDK.

_mail(bound, read_only=..., leaving=...) opens the existing store for one joined seat: a read shares one snapshot with
the check of the seat's current holder; a write runs the bound project's retention pass and the operation in one
BEGIN IMMEDIATE transaction. The env-bound agent-huddle-mcp server re-exports both names unchanged.
"""
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest

import agent_huddle
from agent_huddle.channels import ProtocolError
from agent_huddle.cli import Mailbox, create_configuration, load_configuration
from agent_huddle.discovery import bind
from agent_huddle.team import team_join_registration


class MailboxOpsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        top = Path(temp.name).resolve()
        workspace = top / "work"
        workspace.mkdir()
        self.root = top / "mail"
        create_configuration(self.root, "demo", ["builder", "reviewer"])
        Mailbox(self.root, load_configuration(self.root)).close()
        registration = bind(workspace, self.root, "demo", "work", {})
        joined = team_join_registration(registration, "reviewer", "chat-one", None)
        self.bound = SimpleNamespace(root=self.root, project="demo", role="reviewer", channel=joined["channel"],
                                     identity=joined["identity"], session="chat-one")
        self.insert(("demo", "own", "builder-work", "reviewer-work", None, "own body", time.time(), time.time() + 600,
                     "queued", time.time()))

    def insert(self, row):
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db, db:
            db.execute("INSERT INTO messages (project, message_id, sender, recipient, reply_to, body, created_at, expires_at, state, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)", row)

    def test_the_env_bound_server_reexports_the_moved_operations(self):
        from agent_huddle import mailbox_ops, mcp_server
        self.assertIs(mcp_server._mail, mailbox_ops._mail)
        self.assertIs(mcp_server._ExistingMailbox, mailbox_ops._ExistingMailbox)

    def test_importing_it_loads_neither_the_sdk_nor_the_env_bound_server(self):
        source = str(Path(agent_huddle.__file__).resolve().parents[1])
        env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "WINDIR") if k in os.environ}
        env["PYTHONPATH"] = source
        probe = ("import sys, agent_huddle.mailbox_ops; "
                 "print(sorted(m for m in ('mcp', 'agent_huddle.mcp_server') if m in sys.modules))")
        result = subprocess.run([sys.executable, "-B", "-c", probe], env=env, capture_output=True, text=True,
                                timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "[]")

    def test_an_unjoined_seat_is_refused(self):
        from agent_huddle.mailbox_ops import _mail
        with self.assertRaisesRegex(ProtocolError, "huddle_join"):
            with _mail(SimpleNamespace(**{**vars(self.bound), "identity": None}), read_only=True):
                pass

    def test_a_read_checks_the_current_holder_and_cannot_write(self):
        from agent_huddle.mailbox_ops import _mail
        with _mail(self.bound, read_only=True) as box:
            self.assertEqual(box.get("demo", "own").body, "own body")
            with self.assertRaises(sqlite3.OperationalError):
                box.db.execute("DELETE FROM messages")
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db, db:
            db.execute("UPDATE seats SET session='replacement' WHERE identity='reviewer-work'")
        with self.assertRaisesRegex(ProtocolError, "joined --session"):
            with _mail(self.bound, read_only=True):
                pass

    def test_a_write_retires_old_bodies_of_its_project_in_the_same_transaction(self):
        from agent_huddle.mailbox_ops import _mail
        old = time.time() - 2 * 86400
        self.insert(("demo", "finished", "builder-work", "reviewer-work", None, "old body", old, old + 600,
                     "completed", old))
        with _mail(self.bound, read_only=False) as box:
            self.assertTrue(box.db.in_transaction)
            self.assertEqual(box.ack("demo", "reviewer-work", "own", "received", "chat-one").state, "received")
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db:
            self.assertEqual(dict(db.execute("SELECT message_id, body FROM messages")),
                             {"own": "own body", "finished": ""})
            self.assertEqual(db.execute("SELECT state FROM messages WHERE message_id='own'").fetchone(), ("received",))

    def test_a_leave_is_not_trapped_by_a_roster_edit(self):
        from agent_huddle.mailbox_ops import _mail
        with self.assertRaisesRegex(ProtocolError, "no longer in the configured roster"):
            with _mail(SimpleNamespace(**{**vars(self.bound), "channel": "other"}), read_only=False):
                pass
        with _mail(SimpleNamespace(**{**vars(self.bound), "channel": "other"}), read_only=False, leaving=True) as box:
            self.assertTrue(box.db.in_transaction)


if __name__ == "__main__":
    unittest.main()
