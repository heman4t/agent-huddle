"""The actual remote adapter renews live seats and fences an older process when a chat reattaches."""
from contextlib import closing
from copy import copy
import os
import sqlite3
import time
import unittest
from unittest.mock import patch

from agent_huddle import adapter
import test_remote_adapter


class RemoteAdapterLeaseTests(unittest.TestCase):
    def setUp(self):
        self.hub = test_remote_adapter.RemoteAdapterTests()
        self.addCleanup(self.hub.doCleanups)
        self.hub.setUp()
        self.peer = self.hub.pair("codex")

    def renewed_at(self):
        uri = (self.hub.root / "mailbox.sqlite3").as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            return db.execute("SELECT renewed_at FROM remote_seats WHERE project=? AND identity=?",
                              ("demo", "codex-work")).fetchone()[0]

    def test_eof_of_older_stdio_process_preserves_the_same_chats_successor(self):
        previous = copy(self.peer)
        self.hub.start(previous)
        self.hub.join(previous)
        self.hub.start(self.peer)
        self.hub.join(self.peer)
        self.assertIsNone(previous.proc.child.poll())
        self.assertIsNone(self.peer.proc.child.poll())
        self.assertEqual(previous.proc.call("huddle_inbox", {}, previous.meta)[0], "error")
        previous.proc.stop()
        self.assertEqual(previous.proc.child.returncode, 0)
        self.assertGreater(self.renewed_at(), 0)
        self.assertEqual(self.hub.call(self.peer, "inbox")["messages"], [])
        self.peer.proc.stop()
        self.assertEqual(self.renewed_at(), 0)

    def test_join_starts_real_heartbeats_without_tool_calls_and_close_marks_idle(self):
        with patch.dict(os.environ, self.peer.env, clear=True), patch.object(adapter, "_HEARTBEAT", 0.04):
            app = adapter.Adapter("codex", cwd=str(self.peer.work), environ=self.peer.env)
            try:
                app.join({"channel": "work"}, self.peer.meta)
                first = self.renewed_at()
                end = time.monotonic() + 3
                while self.renewed_at() <= first and time.monotonic() < end:
                    time.sleep(0.02)
                self.assertGreater(self.renewed_at(), first)
            finally:
                app.close()
            self.assertEqual(self.renewed_at(), 0)
