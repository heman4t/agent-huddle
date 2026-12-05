"""The actual remote adapter renews live seats and fences an older process when a chat reattaches."""
from contextlib import closing
from copy import copy
import json
import os
import sqlite3
import threading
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

    def test_paired_adapter_delivers_and_checkpoints_one_addressed_request(self):
        sender = self.hub.pair("claude-code")
        self.hub.start(sender)
        self.hub.join(sender)
        with patch.dict(os.environ, self.peer.env, clear=True):
            app = adapter.Adapter("codex", cwd=str(self.peer.work), environ=self.peer.env)
            try:
                app.join({"channel": "work"}, self.peer.meta)
                chat = next(iter(app._chats.values()))
                self.hub.call(sender, "send", recipient_role="codex", message_id="note", body="hello")
                self.hub.call(sender, "send", recipient_role="codex", message_id="ask", body="check", kind="request")
                calls = []

                def notify(identity, channel, mid):
                    calls.append((identity, channel, mid))
                    return True

                self.assertIs(app._notify_request(chat, chat.seat, None, notify, seconds=0.1), True)
                self.assertIsNone(app._notify_request(chat, chat.seat, None, notify, seconds=0.1))
                self.assertEqual(calls, [("codex-work", "work", "ask")])
            finally:
                app.close()

    def test_joined_paired_listener_wakes_once_and_stops_waiting_on_close(self):
        sender = self.hub.pair("claude-code")
        self.hub.start(sender)
        self.hub.join(sender)
        accepted = threading.Event()

        def enqueue(endpoint, thread_id):
            self.assertEqual(thread_id, self.peer.meta["threadId"])
            accepted.set()
            return True

        with patch.dict(os.environ, self.peer.env, clear=True), patch.object(
                adapter.codex_wake, "notify", side_effect=enqueue) as queue:
            app = adapter.Adapter("codex", cwd=str(self.peer.work), environ=self.peer.env, wake_on_request=True)
            self.addCleanup(app.close)
            receipt = app.join({"channel": "work"}, self.peer.meta)
            self.assertEqual(receipt["request_wake"], "listening")
            chat = next(iter(app._chats.values()))
            listener = chat.listener
            app.join({"channel": "work"}, self.peer.meta)
            self.assertIs(chat.listener, listener)
            self.hub.call(sender, "send", recipient_role="codex", message_id="quiet", body="hello", kind="note")
            self.assertFalse(accepted.wait(0.15))
            request = dict(recipient_role="codex", message_id="ask", body="check", kind="request")
            self.hub.call(sender, "send", **request)
            self.assertTrue(accepted.wait(4))
            self.hub.call(sender, "send", **request)
            app.close()
            self.assertTrue(listener.stopped.is_set())
            self.assertEqual(queue.call_count, 1)

    def test_stdio_reports_hub_capabilities_and_pages_live_seats(self):
        brief = self.peer.work / ".agents" / "huddle" / "brief.json"
        brief.parent.mkdir(parents=True)
        brief.write_text(json.dumps({"version": 1, "purpose": "Fixture",
                                     "channels": [{"name": "work", "purpose": "Current task"}]}), encoding="utf-8")
        self.hub.start(self.peer)
        self.hub.join(self.peer)
        info = self.hub.call(self.peer, "info")
        self.assertIn("roster", info["capabilities"]["network_operations"])
        self.assertEqual(info["foundation"]["roster"], "live")
        self.assertEqual({row["agent"]: row["held"] for row in info["foundation"]["channels"][0]["seats"]},
                         {"codex": True, "claude-code": False})
        pages = [self.hub.call(self.peer, "channels", limit=1, offset=i)["roster"] for i in (0, 1)]
        self.assertEqual([page["has_more"] for page in pages], [True, False])
        seats = {page["seats"][0]["identity"]: page["seats"][0] for page in pages}
        self.assertEqual(seats["codex-work"]["machine_name"], "codex")
        self.assertTrue(seats["codex-work"]["held_by_you"])
        self.assertFalse(seats["claude-code-work"]["held"])

    def test_adapter_keeps_the_established_views_on_an_older_hub(self):
        from agent_huddle import remote
        # The pinned client's checked HTTP 404 result for the two optional protocol additions.
        with patch.dict(os.environ, self.peer.env, clear=True), patch.object(remote, "remote_roster", return_value=None), \
                patch.object(remote, "remote_capabilities", return_value=None):
            app = adapter.Adapter("codex", cwd=str(self.peer.work), environ=self.peer.env)
            try:
                self.assertNotIn("capabilities", app.info({}, self.peer.meta))
                self.assertEqual(app.join({"channel": "work"}, self.peer.meta)["identity"], "codex-work")
                listing = app.channels({}, self.peer.meta)
                self.assertEqual(listing["joined"], "codex-work")
                self.assertNotIn("roster", listing)
            finally:
                app.close()
