"""The stdlib MCP adapter, `agent-huddle mcp --host HOST [--workspace PATH]`, on disposable stores.

Most tests drive adapter.Adapter in this process: its tool handlers take (arguments, _meta) as mcp_stdio hands them.
The surface and signal tests run the real command over stdio with a temporary HOME and XDG directories.
"""
import base64
import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import queue
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from unittest import mock

import agent_huddle
from agent_huddle.cli import Mailbox, create_configuration, json_line, load_configuration
from agent_huddle.discovery import bind
from agent_huddle.leases import Lease, lease_path
from agent_huddle.team import team_join_registration

SOURCE = str(Path(agent_huddle.__file__).resolve().parents[1])
READ_ONLY = ("huddle_info", "huddle_inbox", "huddle_read", "huddle_channels", "huddle_wait")
WRITING = ("huddle_send", "huddle_join", "huddle_ack", "huddle_leave", "huddle_withdraw")
RESERVED = {"take_over", "session", "machine_key", "root"}


def private_env(home: Path) -> dict:
    """A child environment with only a temporary home, config and state, and this checkout's source."""
    env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "WINDIR") if key in os.environ}
    env.update(HOME=str(home), USERPROFILE=str(home), XDG_CONFIG_HOME=str(home / "config"),
               XDG_STATE_HOME=str(home / "state"), LOCALAPPDATA=str(home / "local"), PYTHONPATH=SOURCE,
               PYTHONDONTWRITEBYTECODE="1")
    return env


def derived(machine: bytes, host: str, chat: str) -> str:
    digest = hmac.digest(machine, f"seat-key-v1|{host}|{chat}".encode(), "sha256")
    return "m1-" + base64.b32encode(digest).decode("ascii")[:26]


def fingerprint(machine: bytes) -> str:
    """The machine's fingerprint as chatseat.py documents it."""
    return hmac.digest(machine, b"machine-fingerprint-v1", "sha256").hex()[:32]


class LocalAdapterSurfaceTests(unittest.TestCase):
    """Adopted from Codex's draft (test_adapter_surface.py); PYTHONPATH is made absolute, as the child runs elsewhere."""

    def test_listing_is_offline_and_exposes_only_role_scoped_operations(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            env = private_env(home)
            messages = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                 "params": {"protocolVersion": "2025-11-25", "capabilities": {},
                            "clientInfo": {"name": "local-test", "version": "1"}}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            ]
            wire = "".join(json.dumps(message) + "\n" for message in messages)
            proc = subprocess.run([sys.executable, "-B", "-m", "agent_huddle", "mcp", "--host", "codex"],
                                  input=wire, cwd=home, env=env, text=True, capture_output=True, timeout=5)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stderr, "")
            replies = {r["id"]: r for r in map(json.loads, proc.stdout.splitlines()) if "id" in r}
            self.assertEqual(replies[1]["result"]["protocolVersion"], "2025-11-25")
            tools = {t["name"]: t for t in replies[2]["result"]["tools"]}
            self.assertEqual(sorted(tools), sorted(READ_ONLY + WRITING))
            for name in READ_ONLY:
                self.assertIs(tools[name]["annotations"]["readOnlyHint"], True, name)
            for name in WRITING:
                self.assertIn(name, tools)
                self.assertFalse(tools[name].get("annotations", {}).get("readOnlyHint", False), name)
            for tool in tools.values():
                parameters = tool["inputSchema"].get("properties", {})
                self.assertTrue(RESERVED.isdisjoint(parameters), tool["name"])
                self.assertIs(tool["inputSchema"].get("additionalProperties"), False, tool["name"])
            self.assertLessEqual(tools["huddle_wait"]["inputSchema"]["properties"]["seconds"]["maximum"], 45)
            self.assertEqual(list(home.iterdir()), [])

    def test_the_command_refuses_a_mailbox_root(self):
        with tempfile.TemporaryDirectory() as temp:
            proc = subprocess.run([sys.executable, "-B", "-m", "agent_huddle", "--root", temp, "mcp", "--host", "codex"],
                                  input="", cwd=temp, env=private_env(Path(temp)), text=True, capture_output=True,
                                  timeout=5)
            self.assertEqual(proc.returncode, 2)
            self.assertIn("omit --root", proc.stderr)
            self.assertEqual(proc.stdout, "")


class AdapterTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.top = Path(temp.name).resolve()
        self.workspace = self.top / "repo"
        self.workspace.mkdir()
        self.root = self.top / "mail"
        create_configuration(self.root, "demo", ["codex", "cursor"])
        Mailbox(self.root, load_configuration(self.root)).close()
        self.registration = bind(self.workspace, self.root, "demo", "build", {})
        self.env = {"XDG_CONFIG_HOME": str(self.top / "config"), "LOCALAPPDATA": str(self.top / "local")}
        self.key_file = self.top / ("local" if os.name == "nt" else "config") / "agent-huddle" / "machine.key"

    def adapter(self, host="codex", cwd=None, **kwargs):
        from agent_huddle.adapter import Adapter
        adapter = Adapter(host, cwd=str(self.workspace) if cwd is None else cwd, environ=self.env, **kwargs)
        self.addCleanup(adapter.close)
        return adapter

    def call(self, adapter, name, arguments=None, meta=None):
        (tool,) = [tool for tool in adapter.tools() if tool.name == name]
        return tool.handler(dict(arguments or {}), dict(meta or {}))

    def failure(self, adapter, name, arguments=None, meta=None):
        from agent_huddle.mcp_stdio import ToolError
        with self.assertRaises(ToolError) as caught:
            self.call(adapter, name, arguments, meta)
        return str(caught.exception)

    def seats(self):
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db:
            return dict(db.execute("SELECT identity, session FROM seats WHERE project='demo'"))

    def owners(self):
        """identity -> (session, role, host, machine) of each seat an adapter chat holds."""
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db:
            return {row[0]: row[1:] for row in db.execute(
                "SELECT identity, session, role, host, machine FROM adapter_seats WHERE project='demo'")}

    def record(self, identity="codex-build"):
        """(last_seen, locked) of the adapter record of one seat."""
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db:
            return db.execute("SELECT last_seen, locked FROM adapter_seats WHERE project='demo' AND identity=?",
                              (identity,)).fetchone()

    def age(self, seconds, identity="codex-build"):
        """As if the seat's holder had made no call for this many seconds."""
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db, db:
            db.execute("UPDATE adapter_seats SET last_seen=? WHERE project='demo' AND identity=?",
                       (time.time() - seconds, identity))

    def message(self, message_id, sender, recipient, body="hello", state="queued", kind="handoff"):
        now = time.time()
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db, db:
            db.execute("INSERT INTO messages (project, message_id, sender, recipient, reply_to, body, created_at, expires_at, state, updated_at, kind) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                       ("demo", message_id, sender, recipient, None, body, now, now + 600, state, now, kind))

    def test_info_says_where_identity_and_workspace_come_from_and_writes_nothing(self):
        adapter = self.adapter()
        info = self.call(adapter, "huddle_info", meta={"threadId": "thread-a"})
        self.assertEqual((info["project"], info["role"], info["identity_source"], info["workspace_source"]),
                         ("demo", "codex", "thread_meta", "cwd"))
        self.assertEqual(info["workspace"], str(self.workspace))
        self.assertIsNone(info["joined"])
        self.assertNotIn("problem", info)
        self.assertIn("foundation", info)
        self.assertEqual(self.call(adapter, "huddle_info")["identity_source"], "random")
        self.assertFalse(self.key_file.parent.exists(), "info created the machine key")
        self.assertFalse((self.root / "leases").exists())
        self.assertEqual(self.seats(), {})

    def test_info_reports_a_workspace_problem_beside_what_it_knows(self):
        info = self.call(self.adapter(host="cursor", cwd=""), "huddle_info", {"workspace": "relative/path"})
        self.assertEqual(info["identity_source"], "random")
        self.assertIsNone(info["project"])
        self.assertIn("workspace", info["problem"])

    def test_join_with_no_arguments_takes_the_default_seat_and_never_shows_the_key(self):
        adapter = self.adapter()
        joined = self.call(adapter, "huddle_join", meta={"threadId": "thread-a"})
        self.assertEqual((joined["status"], joined["selection"], joined["identity"], joined["channel"], joined["role"]),
                         ("joined", "default", "codex-build", "build", "codex"))
        self.assertEqual((joined["identity_source"], joined["workspace_source"]), ("thread_meta", "cwd"))
        self.assertIn("foundation", joined)
        key = derived(self.key_file.read_bytes(), "codex", "thread-a")
        self.assertEqual(self.seats(), {"codex-build": key})
        shown = json.dumps(joined) + json.dumps(self.call(adapter, "huddle_info", meta={"threadId": "thread-a"}))
        for secret in (key, "thread-a", self.key_file.read_bytes().hex(), str(self.root)):
            self.assertNotIn(secret, shown)
        again = self.call(adapter, "huddle_join", meta={"threadId": "thread-a"})
        self.assertEqual((again["status"], again["identity"]), ("already_joined", "codex-build"))
        self.assertEqual(self.call(adapter, "huddle_info", meta={"threadId": "thread-a"})["joined"],
                         {"identity": "codex-build", "channel": "build", "lease": "held"})

    def test_codex_writes_nothing_for_a_call_without_its_thread_id_and_info_says_so(self):
        # One Codex process may serve several chats; a process-wide random key would merge them into one seat.
        adapter = self.adapter()
        info = self.call(adapter, "huddle_info")
        self.assertEqual(info["identity_source"], "random")
        self.assertIn("_meta.threadId", info["identity_problem"])
        writes = (("huddle_join", {}), ("huddle_leave", {}), ("huddle_ack", {"message_id": "m-1", "state": "received"}),
                  ("huddle_send", {"recipient_role": "cursor", "message_id": "m-2", "body": "hi"}),
                  ("huddle_withdraw", {"message_id": "m-1"}))
        for name, arguments in writes:
            with self.subTest(name=name, joined=False):
                self.assertIn("_meta.threadId", self.failure(adapter, name, arguments))
        self.assertFalse(self.key_file.parent.exists(), "a refused call created the machine key")
        self.assertEqual(self.seats(), {})
        self.call(adapter, "huddle_join", meta={"threadId": "thread-a"})
        self.assertNotIn("identity_problem", self.call(adapter, "huddle_info", meta={"threadId": "thread-a"}))
        self.message("m-1", "cursor-build", "codex-build")
        for name, arguments in writes:  # nor once a thread of this process holds a seat
            with self.subTest(name=name, joined=True):
                self.assertIn("_meta.threadId", self.failure(adapter, name, arguments, {"threadId": ""}))
        self.assertEqual(list(self.seats()), ["codex-build"])
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT message_id, state FROM messages").fetchall(), [("m-1", "queued")])
        cursor = self.adapter(host="cursor")  # other hosts send no chat ID; their random key is the chat's own
        self.assertNotIn("identity_problem", self.call(cursor, "huddle_info"))
        self.assertEqual(self.call(cursor, "huddle_join")["identity"], "cursor-build")

    def test_a_chat_stays_with_the_first_project_it_looked_at_before_it_joins(self):
        # Found by Codex: info and channels each used a throwaway pin, so a chat saw one project, then another.
        other, unbound = self.top / "other-repo", self.top / "unbound"
        other.mkdir()
        unbound.mkdir()
        create_configuration(self.top / "other-mail", "other", ["codex", "cursor"])
        Mailbox(self.top / "other-mail", load_configuration(self.top / "other-mail")).close()
        bind(other, self.top / "other-mail", "other", "build", {})
        adapter = self.adapter(cwd="")  # the host names no folder, so the model's path counts
        first, second = {"threadId": "thread-a"}, {"threadId": "thread-b"}
        self.assertIn("problem", self.call(adapter, "huddle_info", {"workspace": str(unbound)}, first))  # pins nothing
        self.assertEqual(self.call(adapter, "huddle_info", {"workspace": str(self.workspace)}, first)["project"], "demo")
        moved = self.call(adapter, "huddle_info", {"workspace": str(other)}, first)
        self.assertIsNone(moved["project"])
        self.assertIn("stays with its first project, demo", moved["problem"])
        self.assertIn("stays with its first project, demo",
                      self.failure(adapter, "huddle_channels", {"workspace": str(other)}, first))
        self.assertEqual(self.call(adapter, "huddle_channels", {"workspace": str(self.workspace)}, first)["project"],
                         "demo")
        self.assertEqual(self.call(adapter, "huddle_info", {"workspace": str(other)}, second)["project"], "other")
        self.assertFalse(self.key_file.parent.exists(), "a look created the machine key")
        self.assertIn("stays with its first project, demo",
                      self.failure(adapter, "huddle_join", {"workspace": str(other)}, first))
        self.assertEqual(self.call(adapter, "huddle_join", {"workspace": str(self.workspace)}, first)["project"], "demo")
        self.assertIn("stays with its first project, other",
                      self.failure(adapter, "huddle_join", {"workspace": str(self.workspace)}, second))

    def test_two_threads_in_one_adapter_hold_two_seats(self):
        adapter = self.adapter()
        self.assertEqual(self.call(adapter, "huddle_join", meta={"threadId": "thread-a"})["identity"], "codex-build")
        self.assertIn("held", self.failure(adapter, "huddle_join", meta={"threadId": "thread-b"}))
        second = self.call(adapter, "huddle_join", {"channel": "review"}, meta={"threadId": "thread-b"})
        self.assertEqual(second["identity"], "codex-review")
        seats = self.seats()
        self.assertEqual(sorted(seats), ["codex-build", "codex-review"])
        self.assertNotEqual(seats["codex-build"], seats["codex-review"])

    def test_a_held_lease_refuses_another_adapter_and_a_freed_one_is_taken_at_once(self):
        first, second = self.adapter(), self.adapter()
        self.call(first, "huddle_join", meta={"threadId": "thread-a"})
        before = self.seats()
        self.assertRegex(self.failure(second, "huddle_join", meta={"threadId": "thread-c"}), "held by a running chat")
        self.assertEqual(self.seats(), before)
        first.close()  # as when its process ends: the lease is free, the seat row stays
        taken = self.call(second, "huddle_join", meta={"threadId": "thread-c"})
        self.assertEqual((taken["status"], taken["identity"]), ("joined", "codex-build"))
        self.assertEqual(self.seats(), {"codex-build": derived(self.key_file.read_bytes(), "codex", "thread-c")})

    def test_a_seat_joined_from_the_cli_is_never_taken_over(self):
        team_join_registration(self.registration, "codex", "cli-session", "build")
        self.assertIn("held", self.failure(self.adapter(), "huddle_join", meta={"threadId": "thread-a"}))
        self.assertEqual(self.seats(), {"codex-build": "cli-session"})
        self.assertIsNotNone(lease := Lease.try_acquire(lease_path(self.root, "demo", "codex-build")))
        lease.close()

    def test_a_join_records_the_machine_role_host_and_chat_that_hold_the_seat(self):
        started = time.time()
        self.call(self.adapter(), "huddle_join", meta={"threadId": "thread-a"})
        machine = self.key_file.read_bytes()
        self.assertEqual(self.owners(), {"codex-build": (derived(machine, "codex", "thread-a"), "codex", "codex",
                                                         fingerprint(machine))})
        self.assertNotIn(machine.hex(), json.dumps(self.owners()))
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db:
            (seen,) = db.execute("SELECT last_seen FROM adapter_seats").fetchone()
        self.assertLessEqual(started, seen)
        self.assertLessEqual(seen, time.time())

    def test_a_cli_seat_is_never_taken_whatever_its_session_looks_like(self):
        # The CLI accepts a session that looks like an adapter's key; only the adapter's own record counts.
        team_join_registration(self.registration, "codex", "m1-" + "A" * 26, "build")
        self.assertIn("held", self.failure(self.adapter(), "huddle_join", meta={"threadId": "thread-a"}))
        self.assertEqual(self.seats(), {"codex-build": "m1-" + "A" * 26})
        self.assertEqual(self.owners(), {})

    def test_an_adapter_seat_of_another_machine_or_role_is_never_taken(self):
        first = self.adapter()
        self.call(first, "huddle_join", meta={"threadId": "thread-a"})
        first.close()  # its lease is free
        owned = self.owners()["codex-build"]
        for column, value in (("machine", fingerprint(b"another-machine-key-of-32-bytes!")), ("role", "cursor")):
            with self.subTest(column=column):
                with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db, db:
                    db.execute(f"UPDATE adapter_seats SET {column}=?", (value,))
                self.assertIn("held", self.failure(self.adapter(), "huddle_join", meta={"threadId": "thread-c"}))
                self.assertEqual(self.seats(), {"codex-build": owned[0]})
                with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db, db:
                    db.execute("UPDATE adapter_seats SET machine=?, role=?", (owned[3], owned[1]))
        taken = self.call(self.adapter(), "huddle_join", meta={"threadId": "thread-c"})
        self.assertEqual(taken["identity"], "codex-build")
        self.assertEqual(self.owners()["codex-build"][0], derived(self.key_file.read_bytes(), "codex", "thread-c"))

    def test_the_record_goes_with_the_seat_on_leave_from_the_adapter_or_the_cli(self):
        adapter = self.adapter()
        self.call(adapter, "huddle_join", meta={"threadId": "thread-a"})
        self.call(adapter, "huddle_leave", meta={"threadId": "thread-a"})
        self.assertEqual((self.seats(), self.owners()), ({}, {}))
        self.call(adapter, "huddle_join", meta={"threadId": "thread-a"})
        adapter.close()
        key = derived(self.key_file.read_bytes(), "codex", "thread-a")
        box = Mailbox(self.root, load_configuration(self.root))
        try:
            box.membership("demo", "codex", "build", key, leave=True)
        finally:
            box.close()
        self.assertEqual((self.seats(), self.owners()), ({}, {}))

    def as_050(self):
        """Make the store as 0.5.0 left it, with one message for codex-build."""
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db, db:
            db.execute("DROP TABLE adapter_seats")
            db.execute("DROP TABLE messages")
            db.execute("""CREATE TABLE messages (
                project TEXT NOT NULL, message_id TEXT NOT NULL,
                sender TEXT NOT NULL, recipient TEXT NOT NULL, reply_to TEXT,
                body TEXT NOT NULL, created_at REAL NOT NULL, expires_at REAL NOT NULL,
                state TEXT NOT NULL, updated_at REAL NOT NULL,
                PRIMARY KEY (project, message_id),
                FOREIGN KEY (project, reply_to) REFERENCES messages(project, message_id))""")
            db.execute("INSERT INTO messages VALUES (?,?,?,?,?,?,?,?,?,?)",
                       ("demo", "m-1", "cursor-build", "codex-build", None, "hello", 0, 9999999999, "queued", 0))

    def test_the_first_join_upgrades_a_050_store_and_records_its_seat(self):
        self.as_050()
        adapter = self.adapter()
        self.call(adapter, "huddle_join", meta={"threadId": "thread-a"})
        self.assertEqual(list(self.owners()), ["codex-build"])
        self.assertEqual([m["message_id"] for m in self.call(adapter, "huddle_inbox", meta={"threadId": "thread-a"})
                          ["messages"]], ["m-1"])

    def test_channels_lists_a_050_store_as_it_is(self):
        # Found by Codex: the listing refused a store that the next write would upgrade, as diagnostics accepts it.
        self.as_050()
        listing = self.call(self.adapter(), "huddle_channels", meta={"threadId": "thread-a"})
        self.assertEqual(listing["channels"], [{"channel": "build", "purpose": None, "held": False,
                                                "path_match": False}])
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db:  # read, not upgraded
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='adapter_seats'").fetchone())
        self.assertFalse(self.key_file.parent.exists())

    def test_a_join_without_arguments_takes_back_a_seat_whose_adapter_chat_has_ended(self):
        # Review finding: with no default channel and one channel, the only seat counted as occupied for good.
        workspace = self.top / "undefaulted"
        workspace.mkdir()
        bind(workspace, self.root, "demo", None, {})
        first = self.adapter(cwd=str(workspace))
        self.call(first, "huddle_join", {"channel": "build"}, {"threadId": "thread-a"})
        second = self.adapter(cwd=str(workspace))
        self.assertIn("no vacant channel", self.failure(second, "huddle_join", meta={"threadId": "thread-b"}))
        first.close()  # its process ends
        taken = self.call(second, "huddle_join", meta={"threadId": "thread-b"})
        self.assertEqual((taken["status"], taken["selection"], taken["identity"]), ("joined", "waiting", "codex-build"))
        self.assertEqual(self.seats(), {"codex-build": derived(self.key_file.read_bytes(), "codex", "thread-b")})

    def test_a_join_without_arguments_never_counts_a_cli_seat_as_vacant(self):
        workspace = self.top / "undefaulted"
        workspace.mkdir()
        registration = bind(workspace, self.root, "demo", None, {})
        team_join_registration(registration, "codex", "cli-session", "build")
        self.assertIn("no vacant channel", self.failure(self.adapter(cwd=str(workspace)), "huddle_join",
                                                        meta={"threadId": "thread-b"}))
        self.assertEqual(self.seats(), {"codex-build": "cli-session"})

    def test_the_same_chat_restarting_reattaches_while_its_old_process_ends(self):
        from agent_huddle import adapter as module
        old = self.adapter()
        self.call(old, "huddle_join", meta={"threadId": "thread-a"})
        ending = threading.Timer(0.5, old.close)  # the old process still holds the lock for a moment
        ending.start()
        self.addCleanup(ending.cancel)
        new = self.adapter()
        started = time.monotonic()
        again = self.call(new, "huddle_join", meta={"threadId": "thread-a"})
        self.assertLess(time.monotonic() - started, module._REATTACH)
        self.assertEqual((again["status"], again["identity"]), ("already_joined", "codex-build"))
        self.assertEqual(self.call(new, "huddle_info", meta={"threadId": "thread-a"})["joined"]["lease"], "held")
        self.assertEqual(self.record()[1], 1)
        # A process of the same chat that goes on running keeps the seat; the restart stops waiting and says so.
        with mock.patch.object(module, "_REATTACH", 0.3):
            started = time.monotonic()
            self.assertIn("held by a running chat",
                          self.failure(self.adapter(), "huddle_join", meta={"threadId": "thread-a"}))
            self.assertGreaterEqual(time.monotonic() - started, 0.3)

    def test_discovering_an_existing_key_never_removes_its_staged_name(self):
        machine = b"k" * 32
        self.key_file.parent.mkdir(parents=True, mode=0o700)
        self.key_file.write_bytes(machine)
        self.key_file.chmod(0o600)
        staged = self.key_file.with_name(".machine.key-live.tmp")
        os.link(self.key_file, staged)
        adapter = self.adapter()
        for name in ("huddle_info", "huddle_channels"):
            self.call(adapter, name, meta={"threadId": "thread-a"})
            self.assertTrue(staged.exists())

    def test_wake_only_notifies_the_current_process_of_a_resumed_claude_chat(self):
        from agent_huddle.leases import release_seat
        workspace = self.top / "claude"
        workspace.mkdir()
        bind(workspace, self.root, "demo", "build", {"claude-code": "cursor"})
        self.env["CLAUDE_CODE_SESSION_ID"] = "resuming"
        old, waiting, resumed = (self.adapter("claude-code", cwd=str(workspace), wake=True) for _ in range(3))
        self.call(old, "huddle_join")
        release_seat(self.root, "demo", "cursor-build", yes=True)
        self.call(waiting, "huddle_join")
        self.message("incoming", "codex-build", "cursor-build", kind="request")

        def deliver(adapter, expected=None):
            before = self.record("cursor-build")
            chat = next(iter(adapter._chats.values()))
            seat = chat.seat
            notify = mock.Mock(return_value=True)
            adapter._notify_request(chat, seat, adapter._leases[seat.lease_file], notify)
            self.assertEqual(notify.call_args_list, [mock.call("cursor-build", "build", expected)] if expected else [])
            self.assertEqual(self.record("cursor-build"), before)

        deliver(old)
        deliver(waiting, "incoming")
        self.assertIsNone(Lease.try_acquire(lease_path(self.root, "demo", "cursor-build")))
        old.close()
        self.call(resumed, "huddle_join")
        self.message("second-incoming", "codex-build", "cursor-build", kind="request")
        deliver(waiting)
        deliver(resumed, "second-incoming")
        self.assertEqual(self.call(resumed, "huddle_inbox")["messages"][0]["state"], "queued")

    def test_request_wake_tracks_only_unseen_live_root_requests_for_its_held_seat(self):
        from unittest.mock import Mock
        workspace = self.top / "requests"
        workspace.mkdir()
        bind(workspace, self.root, "demo", "build", {"claude-code": "cursor"})
        self.env["CLAUDE_CODE_SESSION_ID"] = "resume-this-receiver"
        receiver = self.adapter("claude-code", cwd=str(workspace))
        self.call(receiver, "huddle_join")
        for i in range(31):
            self.message(f"other-{i}", "codex-build", "cursor-build")
        for name in ("reply", "expired", "received", "wrong-seat", "first", "second"):
            target = "cursor-review" if name == "wrong-seat" else "cursor-build"
            self.message(name, "codex-build", target)
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db, db:
            db.execute("UPDATE messages SET kind='request' WHERE message_id NOT LIKE 'other-%'")
            db.execute("UPDATE messages SET reply_to='other-0' WHERE message_id='reply'")
            db.execute("UPDATE messages SET expires_at=1 WHERE message_id='expired'")
            db.execute("UPDATE messages SET state='received' WHERE message_id='received'")

        def deliver(adapter, callback):
            chat = next(iter(adapter._chats.values()))
            seat = chat.seat
            return adapter._notify_request(chat, seat, adapter._leases[seat.lease_file], callback)

        failed = Mock(return_value=False)
        delivered = Mock(return_value=True)
        self.assertIs(deliver(receiver, failed), False)
        failed.assert_called_once_with("cursor-build", "build", "first")
        self.assertIs(deliver(receiver, delivered), True)
        self.assertEqual(delivered.call_args.args[-1], "first")
        receiver.close()
        resumed = self.adapter("claude-code", cwd=str(workspace))
        self.call(resumed, "huddle_join")
        self.assertIs(deliver(resumed, delivered), True)
        self.assertEqual(delivered.call_args.args[-1], "second")
        self.assertIsNone(deliver(resumed, delivered))
        self.assertEqual(delivered.call_count, 2)

    def joined_with_pending_request(self):
        receiver = self.adapter()
        meta = {"threadId": "request-owner"}
        self.call(receiver, "huddle_join", meta=meta)
        chat = next(iter(receiver._chats.values()))
        self.message("pending", "cursor-build", chat.seat.identity)
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db, db:
            db.execute("UPDATE messages SET kind='request' WHERE message_id='pending'")
        return receiver, chat, meta

    def assert_released_before_wake(self, stop):
        from concurrent.futures import ThreadPoolExecutor
        from agent_huddle.wake import WakeCursor

        receiver, chat, meta = self.joined_with_pending_request()
        seat = chat.seat
        cursor = WakeCursor.for_seat(self.root, seat.project, seat.identity, self.env)
        reserved, resume = threading.Event(), threading.Event()
        save = WakeCursor._save

        def paused_save(cursor, mid):
            save(cursor, mid)
            if mid is not None:
                reserved.set()
                self.assertTrue(resume.wait(5))

        notify = mock.Mock(return_value=True)
        with mock.patch.object(WakeCursor, "_save", paused_save), ThreadPoolExecutor() as workers:
            wake = workers.submit(receiver._notify_request, chat, seat, receiver._leases[seat.lease_file], notify)
            try:
                self.assertTrue(reserved.wait(2))
                workers.submit(stop, receiver, meta).result(timeout=2)
            finally:
                resume.set()
            self.assertIs(wake.result(timeout=2), False)
        notify.assert_not_called()
        self.assertIsNone(cursor.read(), "the successor must still be able to announce this request")

    def test_close_while_saving_wake_receipt_preserves_request_for_successor(self):
        self.assert_released_before_wake(lambda receiver, meta: receiver.close())

    def test_leave_while_saving_wake_receipt_preserves_request_for_successor(self):
        self.assert_released_before_wake(lambda receiver, meta: receiver.leave({}, meta))

    def test_external_release_while_saving_wake_receipt_preserves_request_for_successor(self):
        def release(receiver, meta):
            with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db, db:
                db.execute("DELETE FROM seats WHERE project='demo' AND identity='codex-build'")
        self.assert_released_before_wake(release)

    def test_close_remains_bounded_when_a_host_was_already_called(self):
        from concurrent.futures import ThreadPoolExecutor

        receiver, chat, _ = self.joined_with_pending_request()
        seat = chat.seat
        called, resume = threading.Event(), threading.Event()

        def notify(*args):
            called.set()
            self.assertTrue(resume.wait(5))
            return True

        with ThreadPoolExecutor() as workers:
            wake = workers.submit(receiver._notify_request, chat, seat, receiver._leases[seat.lease_file], notify)
            try:
                self.assertTrue(called.wait(2))
                workers.submit(receiver.close).result(timeout=2)
            finally:
                resume.set()
            self.assertTrue(wake.result(timeout=2))

    def test_uncertain_host_delivery_advances_cursor_but_selection_or_known_failure_does_not(self):
        from agent_huddle.wake import WakeCursor
        from contextlib import redirect_stderr
        from io import StringIO
        from unittest.mock import Mock
        cursor = WakeCursor.for_seat(self.root, "demo", "cursor-build", self.env)
        notify = Mock(side_effect=TimeoutError("unknown host result"))
        with self.assertRaises(TimeoutError):
            cursor.deliver(Mock(side_effect=TimeoutError("lookup timed out")), notify)
        self.assertIsNone(cursor.read())
        notify.assert_not_called()
        log = StringIO()
        with redirect_stderr(log):
            self.assertTrue(cursor.deliver(lambda after: "req-1", notify))
        self.assertIn("uncertain", log.getvalue())
        self.assertEqual(cursor.read(), "req-1")
        self.assertFalse(cursor.deliver(lambda after: "req-2", lambda mid: False))
        self.assertEqual(cursor.read(), "req-1")
        self.assertTrue(cursor.deliver(lambda after: "req-2", lambda mid: True))
        self.assertEqual(cursor.read(), "req-2")

    def test_a_host_process_exit_after_dispatch_cannot_repeat_a_paid_wake(self):
        from agent_huddle.wake import WakeCursor
        cursor = WakeCursor.for_seat(self.root, "demo", "cursor-build", self.env)

        def send_and_exit(mid):
            self.assertEqual(cursor.read(), mid)
            raise SystemExit()

        with self.assertRaises(SystemExit):
            cursor.deliver(lambda after: "first", send_and_exit)
        notify = mock.Mock()
        self.assertIsNone(cursor.deliver(lambda after: None if after == "first" else "first", notify))
        notify.assert_not_called()
        self.assertFalse(cursor.deliver(lambda after: "second", lambda mid: False))
        self.assertEqual(cursor.read(), "first")

    def test_rejoining_reuses_listener_and_reports_native_queue_availability(self):
        adapter = self.adapter(wake_on_request=True)
        meta = {"threadId": THREAD_A}
        with mock.patch("agent_huddle.codex_wake.route", return_value=None):
            receipt = self.call(adapter, "huddle_join", meta=meta)
            self.assertIs(receipt["native_queue_available"], False)
            self.assertIsNone(receipt["request_wake_transport"])
            self.assertEqual(receipt["request_wake"], "listening")
            chat = next(iter(adapter._chats.values()))
            first = chat.listener
            self.call(adapter, "huddle_join", meta=meta)
            self.assertIs(chat.listener, first)
        with mock.patch("agent_huddle.codex_wake.route", return_value="local_queue"):
            info = self.call(adapter, "huddle_info", meta=meta)
            self.assertIs(info["native_queue_available"], True)
            self.assertEqual(info["request_wake_transport"], "local_queue")
        self.call(adapter, "huddle_leave", meta=meta)
        self.assertTrue(first.stopped.is_set())

    def test_a_local_request_listener_reads_armed_until_the_chat_leaves(self):
        from agent_huddle.wake import listener_status
        adapter = self.adapter(wake_on_request=True)
        meta = {"threadId": THREAD_A}
        with mock.patch("agent_huddle.codex_wake.route", return_value=None):
            receipt = self.call(adapter, "huddle_join", meta=meta)
        self.assertEqual(receipt["request_wake"], "listening")
        deadline = time.monotonic() + 3
        while listener_status(self.root, "demo", receipt["identity"], self.env) != "armed":
            self.assertLess(time.monotonic(), deadline, "the adapter's listener never held the lease")
            time.sleep(0.01)
        chat = next(iter(adapter._chats.values()))
        worker = next(thread for thread in adapter._wake_threads if thread.is_alive())
        self.call(adapter, "huddle_leave", meta=meta)
        self.assertTrue(chat.listener is None or chat.listener.stopped.is_set())
        worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertEqual(listener_status(self.root, "demo", receipt["identity"], self.env), "unarmed")

    def test_a_listener_lease_that_cannot_be_taken_reports_unavailable(self):
        from agent_huddle.leases import ListenerLease
        adapter = self.adapter(wake_on_request=True)
        meta = {"threadId": THREAD_A}
        with mock.patch("agent_huddle.codex_wake.route", return_value=None), \
                mock.patch.object(ListenerLease, "hold", side_effect=OSError("no lease")):
            self.call(adapter, "huddle_join", meta=meta)
            worker = next(thread for thread in adapter._wake_threads)
            worker.join(3)
            self.assertFalse(worker.is_alive())
            chat = next(iter(adapter._chats.values()))
            self.assertEqual(chat.listener.status, "unavailable")
            self.assertIsNone(chat.listener.changes)
            self.assertEqual(self.call(adapter, "huddle_info", meta=meta)["request_wake"], "unavailable")

    def _join_while_the_lease_is_slow(self, adapter, meta, outcome):
        """Start huddle_join while taking the listener lease is held up; outcome() runs once it is let go."""
        from agent_huddle.leases import ListenerLease
        real, waiting, go = ListenerLease.hold, threading.Event(), threading.Event()

        def slow_hold(path, cancel=None):
            waiting.set()
            go.wait(10)
            return outcome(real, path, cancel)

        patch = mock.patch.object(ListenerLease, "hold", side_effect=slow_hold)
        patch.start()
        self.addCleanup(patch.stop)
        receipts = []
        with mock.patch("agent_huddle.codex_wake.route", return_value=None):
            joining = threading.Thread(target=lambda: receipts.append(self.call(adapter, "huddle_join", meta=meta)))
            joining.start()
            self.assertTrue(waiting.wait(5), "the listener never tried to take its lease")
            return joining, go, receipts

    def test_a_join_reports_listening_only_once_the_listener_holds_its_lease(self):
        from agent_huddle.wake import listener_status
        adapter = self.adapter(wake_on_request=True)
        meta = {"threadId": THREAD_A}
        joining, go, receipts = self._join_while_the_lease_is_slow(adapter, meta, lambda real, path, cancel: real(path, cancel=cancel))
        joining.join(0.3)
        self.assertTrue(joining.is_alive(), "the join reported before the listener held its lease")
        go.set()
        joining.join(5)
        self.assertEqual(receipts[0]["request_wake"], "listening")
        self.assertEqual(listener_status(self.root, "demo", receipts[0]["identity"], self.env), "armed")

    def test_a_join_whose_listener_lease_fails_while_it_waits_reports_unavailable(self):
        adapter = self.adapter(wake_on_request=True)
        meta = {"threadId": THREAD_A}

        def refuse(real, path, cancel):
            raise OSError("no lease")

        joining, go, receipts = self._join_while_the_lease_is_slow(adapter, meta, refuse)
        joining.join(0.3)
        self.assertTrue(joining.is_alive(), "the join reported before the listener knew its lease")
        go.set()
        joining.join(5)
        self.assertEqual(receipts[0]["request_wake"], "unavailable")
        self.assertEqual(self.call(adapter, "huddle_info", meta=meta)["request_wake"], "unavailable")

    def test_a_listener_still_taking_its_lease_reads_starting_and_a_shutdown_frees_it(self):
        from agent_huddle.leases import ListenerLease
        from agent_huddle.wake import listener_status
        adapter = self.adapter(wake_on_request=True)
        meta = {"threadId": THREAD_A}
        with mock.patch.object(ListenerLease, "PATIENCE", 0.1):  # the join waits only this long, plus a little
            joining, go, receipts = self._join_while_the_lease_is_slow(adapter, meta, lambda real, path, cancel: real(path, cancel=cancel))
            joining.join(5)
        self.assertEqual(receipts[0]["request_wake"], "starting")
        worker = next(thread for thread in adapter._wake_threads if thread.is_alive())
        self.call(adapter, "huddle_leave", meta=meta)
        go.set()  # the lease is taken only now, after the chat left
        worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(listener_status(self.root, "demo", receipts[0]["identity"], self.env), "unarmed")

    def test_a_stalled_listener_lease_blocks_neither_another_chat_nor_shutdown(self):
        from agent_huddle import leases
        adapter = self.adapter(wake_on_request=True)
        stalled, outcomes = threading.Event(), []

        def never(fd):  # a probe that never lets go: the listener keeps retrying
            stalled.set()
            return False

        def join():
            try:
                outcomes.append(self.call(adapter, "huddle_join", meta={"threadId": THREAD_A}))
            except Exception as error:  # a join cut short by shutdown may refuse; it must not hang
                outcomes.append(error)

        with mock.patch.object(leases, "_try_shared", side_effect=never), \
                mock.patch("agent_huddle.codex_wake.route", return_value=None):
            joining = threading.Thread(target=join)
            joining.start()
            self.assertTrue(stalled.wait(5), "the listener never tried to take its lease")
            started = time.monotonic()
            self.call(adapter, "huddle_info", meta={"threadId": THREAD_B})
            self.assertLess(time.monotonic() - started, 0.5, "another chat waited on this chat's listener")
            self.assertEqual(self.call(adapter, "huddle_info", meta={"threadId": THREAD_A})["request_wake"], "starting")
            started = time.monotonic()
            adapter.close()
            self.assertLess(time.monotonic() - started, 1.0, "shutdown waited on a stalled listener lease")
            joining.join(1.0)
            self.assertFalse(joining.is_alive(), "the join kept waiting after shutdown")
        for worker in adapter._wake_threads:
            worker.join(1.0)
            self.assertFalse(worker.is_alive(), "the listener kept retrying after shutdown")

    def test_a_waiting_listener_retires_once_a_resumed_process_takes_the_seat(self):
        from agent_huddle.leases import release_seat
        from agent_huddle.wake import listener_status
        old = self.adapter()
        self.call(old, "huddle_join", meta={"threadId": THREAD_A})
        release_seat(self.root, "demo", "codex-build", yes=True)  # the former process still holds the OS lease
        with mock.patch("agent_huddle.codex_wake.route", return_value=None):
            waiting = self.adapter(wake_on_request=True)
            self.call(waiting, "huddle_join", meta={"threadId": THREAD_A})
        (chat,) = waiting._chats.values()
        self.assertEqual(waiting._lease_state(chat.seat), "waiting")
        self.assertEqual(listener_status(self.root, "demo", "codex-build", self.env), "armed")
        old.close()
        resumed = self.adapter()  # the same chat, resumed in a new process without request wakes
        self.call(resumed, "huddle_join", meta={"threadId": THREAD_A})
        self.message("incoming", "cursor-build", "codex-build", kind="request")
        # No call to the waiting adapter: its own listener must see that it no longer holds the seat.
        deadline = time.monotonic() + 5
        while listener_status(self.root, "demo", "codex-build", self.env) != "unarmed" and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(listener_status(self.root, "demo", "codex-build", self.env), "unarmed")
        for worker in waiting._wake_threads:
            worker.join(2)
        self.assertFalse([worker for worker in waiting._wake_threads if worker.is_alive()])
        self.assertEqual(self.call(resumed, "huddle_info", meta={"threadId": THREAD_A})["joined"]["lease"], "held")
        self.assertIn("no longer holds its seat", self.failure(waiting, "huddle_inbox", meta={"threadId": THREAD_A}))

    def test_a_listener_that_finds_its_seat_released_frees_the_lock_for_the_resumed_chat(self):
        from agent_huddle.leases import release_seat
        from agent_huddle.wake import listener_status
        with mock.patch("agent_huddle.codex_wake.route", return_value=None):
            holder = self.adapter(wake_on_request=True)
            self.call(holder, "huddle_join", meta={"threadId": THREAD_A})
        (chat,) = holder._chats.values()
        self.assertEqual(holder._lease_state(chat.seat), "held")
        self.assertEqual(listener_status(self.root, "demo", "codex-build", self.env), "armed")
        release_seat(self.root, "demo", "codex-build", yes=True)  # its listener reads the vacated seat first
        # No call to the holder: its listener's refused read must confirm the loss and give up the OS lock.
        path, deadline = lease_path(self.root, "demo", "codex-build"), time.monotonic() + 5
        while chat.seat is not None and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertIsNone(chat.seat, "the holder kept a released seat")
        free = Lease.try_acquire(path)
        self.assertIsNotNone(free, "the holder kept the OS lock of a released seat")
        free.close()
        self.assertEqual(listener_status(self.root, "demo", "codex-build", self.env), "unarmed")
        self.assertIn("no longer holds its seat", self.failure(holder, "huddle_inbox", meta={"threadId": THREAD_A}))
        resumed = self.adapter()
        self.call(resumed, "huddle_join", meta={"threadId": THREAD_A})
        self.assertEqual(self.call(resumed, "huddle_info", meta={"threadId": THREAD_A})["joined"]["lease"], "held")

    def test_a_listener_that_reads_its_own_upgrade_mid_check_keeps_listening(self):
        from agent_huddle import adapter as adapter_module
        from agent_huddle.leases import release_seat
        from agent_huddle.wake import listener_status
        old, cursor = self.adapter(), self.adapter(host="cursor")
        self.call(cursor, "huddle_join")
        self.call(old, "huddle_join", meta={"threadId": THREAD_A})
        release_seat(self.root, "demo", "codex-build", yes=True)
        with mock.patch("agent_huddle.codex_wake.route", return_value=None):
            waiting = self.adapter(wake_on_request=True)
            self.call(waiting, "huddle_join", meta={"threadId": THREAD_A})
        (chat,) = waiting._chats.values()
        listener = chat.listener
        old.close()
        real_mail, real_active, confirmed = adapter_module._mail, waiting._active, []
        upgraded, sending = threading.Event(), threading.Event()

        def upgrade_then_read(seat, **kwargs):
            # The listener has checked that its entry is current and is about to open its read. Right then, this
            # chat's own write takes the freed lock and commits held: the record will say held while the
            # listener's entry still says waiting.
            if threading.current_thread().name == "huddle-request-wake" and not upgraded.is_set():
                upgraded.set()
                sending.set()
                try:
                    self.call(waiting, "huddle_send", {"recipient_role": "cursor", "message_id": "m-1", "body": "hi"},
                              {"threadId": THREAD_A})
                finally:
                    sending.clear()
            return real_mail(seat, **kwargs)

        def spy(chat):
            result = real_active(chat)
            if threading.current_thread().name == "huddle-request-wake" and not sending.is_set():
                confirmed.append(result is not None)  # recorded once the confirmation has finished
            return result

        with mock.patch.object(adapter_module, "_mail", upgrade_then_read), \
                mock.patch.object(waiting, "_active", side_effect=spy):
            self.message("poke", "cursor-build", "codex-build")
            deadline = time.monotonic() + 5
            while not confirmed and time.monotonic() < deadline:
                time.sleep(0.02)
        self.assertEqual(confirmed, [True], "the listener never confirmed its own upgrade, or took it as a loss")
        self.assertEqual(waiting._lease_state(chat.seat), "held")
        self.assertIs(chat.listener, listener)
        self.assertFalse(listener.stopped.is_set())
        self.assertEqual(listener_status(self.root, "demo", "codex-build", self.env), "armed")

    def test_a_refusal_read_before_the_chat_rejoins_leaves_the_rejoined_listener_waking(self):
        from agent_huddle.leases import release_seat
        from agent_huddle.wake import listener_status
        notified = mock.Mock(return_value=True)
        with mock.patch("agent_huddle.codex_wake.route", return_value=None), \
                mock.patch("agent_huddle.codex_wake.notify", notified):
            adapter = self.adapter(wake_on_request=True)
            self.call(adapter, "huddle_join", {"channel": "build"}, meta={"threadId": THREAD_A})
            (chat,) = adapter._chats.values()
            listener, real_active = chat.listener, adapter._active
            reached, gate = threading.Event(), threading.Event()

            def held_before_confirming(chat):
                if threading.current_thread().name == "huddle-request-wake" and not reached.is_set():
                    reached.set()  # the listener's read of the released seat was refused a moment ago
                    gate.wait(5)
                return real_active(chat)

            with mock.patch.object(adapter, "_active", side_effect=held_before_confirming):
                release_seat(self.root, "demo", "codex-build", yes=True)
                self.assertTrue(reached.wait(5))
                # The same chat rejoins before the listener confirms: the seat is valid again under a new lease entry.
                self.call(adapter, "huddle_join", {"channel": "build"}, meta={"threadId": THREAD_A})
                self.assertIs(chat.listener, listener)
                gate.set()
                self.message("incoming", "cursor-build", "codex-build", kind="request")
                deadline = time.monotonic() + 5
                while not notified.called and time.monotonic() < deadline:
                    time.sleep(0.02)
            self.assertEqual(notified.call_count, 1, f"the rejoined chat was not woken ({listener.status})")
            self.assertEqual(listener.status, "listening")
            self.assertEqual(listener_status(self.root, "demo", "codex-build", self.env), "armed")
            self.assertEqual(adapter._lease_state(chat.seat), "held")

    def test_a_roster_edit_ends_the_listener_but_keeps_the_seat(self):
        from agent_huddle import mailbox_ops
        with mock.patch("agent_huddle.codex_wake.route", return_value=None):
            adapter = self.adapter(wake_on_request=True)
            self.call(adapter, "huddle_join", {"channel": "build"}, meta={"threadId": THREAD_A})
        (chat,) = adapter._chats.values()
        listener = chat.listener
        # The same lease generation is refused: not a stale read to retry, and not a loss of the seat.
        with mock.patch.object(mailbox_ops, "channel_seats", return_value={}):
            self.message("poke", "cursor-build", "codex-build")
            deadline = time.monotonic() + 5
            while listener.status != "unavailable" and time.monotonic() < deadline:
                time.sleep(0.02)
        self.assertEqual(listener.status, "unavailable")
        self.assertIsNotNone(chat.seat)
        self.assertEqual(adapter._lease_state(chat.seat), "held")

    # --- A same-chat rejoin whose transaction rolls back after claim: select() sees the transient entry, check() returns None, and the queued request is never woken
    def test_a_rejoin_whose_commit_fails_mid_check_leaves_the_pending_request_waking(self):
        # A same-chat huddle_join publishes a new lease entry inside its write transaction (claim), then its
        # COMMIT fails and undo restores the old entry. A listener check that snapshotted the old entry and
        # reached select() while the new one was published must still wake the chat for the queued request:
        # the seat stays validly held, and a rolled-back transaction writes nothing that would wake the listener.
        import types
        from agent_huddle import mail_events, team
        from agent_huddle.mcp_stdio import ToolError
        notified = mock.Mock(return_value=True)
        real_wait = mail_events.MailChanges.wait
        checked, armed, inserted, drained = [], threading.Event(), threading.Event(), threading.Event()
        reading, claimed, selected = threading.Event(), threading.Event(), threading.Event()

        def draining(changes, timeout=None):
            changed = real_wait(changes, timeout)
            if (changed and armed.is_set() and not drained.is_set()
                    and threading.current_thread().name == "huddle-request-wake"):
                inserted.wait(5)  # the request's commit has finished: take in all of its file changes
                while real_wait(changes, 0):
                    pass
                drained.set()
            return changed

        with mock.patch("agent_huddle.codex_wake.route", return_value=None), \
                mock.patch("agent_huddle.codex_wake.notify", notified), \
                mock.patch.object(mail_events.MailChanges, "wait", draining):
            adapter = self.adapter(wake_on_request=True)
            real_notify_request = adapter._notify_request

            def gated(chat_, seat_, entry_, notify_, **kwargs):
                gate = (threading.current_thread().name == "huddle-request-wake" and drained.is_set()
                        and not reading.is_set())
                if gate:
                    reading.set()  # check() took its entry snapshot just before this call
                    claimed.wait(5)  # the rejoin's claim has now published its new entry
                try:
                    return real_notify_request(chat_, seat_, entry_, notify_, **kwargs)
                finally:
                    checked.append(entry_)
                    if gate:
                        selected.set()

            class FailingCommit:
                """The join's connection, whose COMMIT fails once the listener has read the published entry."""
                def __init__(self, real):
                    self._real = real

                def __getattr__(self, name):
                    return getattr(self._real, name)

                def __enter__(self):
                    return self

                def __exit__(self, kind, value, traceback):
                    if kind is None:
                        claimed.set()
                        selected.wait(2)  # a listener that waits for the join instead lets it go on
                        self._real.rollback()
                        raise sqlite3.OperationalError("database is locked")
                    return self._real.__exit__(kind, value, traceback)

            with mock.patch.object(adapter, "_notify_request", gated):
                self.call(adapter, "huddle_join", {"channel": "build"}, meta={"threadId": THREAD_A})
                (chat,) = adapter._chats.values()
                seat, listener = chat.seat, chat.listener
                original = adapter._leases[seat.lease_file]
                deadline = time.monotonic() + 5
                while not checked and time.monotonic() < deadline:  # the listener's first look has finished
                    time.sleep(0.01)
                self.assertTrue(checked, "the listener never looked")
                armed.set()
                self.message("incoming", "cursor-build", "codex-build", kind="request")
                inserted.set()
                self.assertTrue(reading.wait(5), "the request did not start a listener check")
                outcome = []

                def rejoin():
                    try:
                        outcome.append(self.call(adapter, "huddle_join", {"channel": "build"},
                                                 meta={"threadId": THREAD_A}))
                    except Exception as error:
                        outcome.append(error)

                failing = types.SimpleNamespace(connect=lambda *a, **k: FailingCommit(sqlite3.connect(*a, **k)))
                with mock.patch.object(team, "sqlite3", failing):
                    joining = threading.Thread(target=rejoin)
                    joining.start()
                    joining.join(10)
                self.assertFalse(joining.is_alive())
                self.assertTrue(selected.wait(5), "the listener's gated check never finished")
                self.assertIsInstance(outcome[0], ToolError)
                # The seat is still validly held under the original generation.
                self.assertIs(chat.seat, seat)
                self.assertIs(adapter._leases[seat.lease_file], original)
                self.assertEqual(self.record()[1], 1)
                self.assertEqual(self.seats()["codex-build"], seat.session)
                self.assertIs(chat.listener, listener)
                deadline = time.monotonic() + 3
                while not notified.called and time.monotonic() < deadline:
                    time.sleep(0.02)
                woken = notified.called
                # Diagnostic: an unrelated write to another seat's mail.
                self.message("unrelated", "codex-build", "cursor-build")
                deadline = time.monotonic() + 3
                while not notified.called and time.monotonic() < deadline:
                    time.sleep(0.02)
            self.assertTrue(woken, f"the queued request did not wake the chat after its rejoin was rolled back "
                                   f"(listener {listener.status}; woken after an unrelated write: {notified.called})")
            self.assertEqual(notified.call_count, 1)

    # --- A waiting chat's rejoin takes the freed lock and then rolls back: the listener reads the record through the rolled-back (session, fresh) entry, on_lost fires, _active keeps the seat, and check() returns None to the idle wait
    def test_a_waiting_check_that_reads_a_rolled_back_upgrade_still_wakes(self):
        # A waiting chat's rejoin takes the freed lock and publishes (session, fresh lease) inside its write
        # transaction, then its COMMIT fails: the record stays locked=0 and undo restores the waiting entry. A
        # check that snapshotted the published entry reads the record as another holder's (on_lost); _active keeps
        # the seat, and check() returns None to the idle wait. The queued request must still wake the chat.
        import types
        from agent_huddle import adapter as adapter_module, mail_events, team
        from agent_huddle.leases import release_seat
        from agent_huddle.mcp_stdio import ToolError
        notified = mock.Mock(return_value=True)
        real_wait, real_mail = mail_events.MailChanges.wait, adapter_module._mail
        checked, seen, lost = [], [], []
        armed, woke, claimed, reading, inserted = (threading.Event() for _ in range(5))

        def held_after_waking(changes, timeout=None):
            changed = real_wait(changes, timeout)
            if (changed and armed.is_set() and not woke.is_set()
                    and threading.current_thread().name == "huddle-request-wake"):
                inserted.wait(5)  # the request's commit has finished: take in all of its file changes
                while real_wait(changes, 0):
                    pass
                woke.set()
                claimed.wait(5)  # the next check snapshots the rejoin's published entry
            return changed

        def mail(seat, **kwargs):
            if threading.current_thread().name == "huddle-request-wake" and woke.is_set():
                reading.set()  # select() found the published entry current; candidate opens its read now
            return real_mail(seat, **kwargs)

        class FailingCommit:
            def __init__(self, real):
                self._real = real

            def __getattr__(self, name):
                return getattr(self._real, name)

            def __enter__(self):
                return self

            def __exit__(self, kind, value, traceback):
                if kind is None:
                    claimed.set()
                    reading.wait(2)  # a listener that waits for the join instead lets it go on
                    self._real.rollback()
                    raise sqlite3.OperationalError("database is locked")
                return self._real.__exit__(kind, value, traceback)

        old = self.adapter()
        self.call(old, "huddle_join", meta={"threadId": THREAD_A})
        release_seat(self.root, "demo", "codex-build", yes=True)  # the former process still holds the OS lock
        with mock.patch("agent_huddle.codex_wake.route", return_value=None), \
                mock.patch("agent_huddle.codex_wake.notify", notified), \
                mock.patch.object(mail_events.MailChanges, "wait", held_after_waking), \
                mock.patch.object(adapter_module, "_mail", mail):
            waiting = self.adapter(wake_on_request=True)
            real_notify_request = waiting._notify_request

            def spied(chat_, seat_, entry_, notify_, **kwargs):
                on_lost = kwargs.pop("on_lost")
                if threading.current_thread().name == "huddle-request-wake" and woke.is_set():
                    seen.append(entry_)

                def noted():
                    lost.append(entry_)
                    on_lost()
                try:
                    return real_notify_request(chat_, seat_, entry_, notify_, on_lost=noted, **kwargs)
                finally:
                    checked.append(entry_)

            with mock.patch.object(waiting, "_notify_request", spied):
                self.call(waiting, "huddle_join", meta={"threadId": THREAD_A})
                (chat,) = waiting._chats.values()
                seat, listener = chat.seat, chat.listener
                original = waiting._leases[seat.lease_file]
                self.assertEqual(waiting._lease_state(seat), "waiting")
                deadline = time.monotonic() + 5
                while not checked and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(checked, "the listener never looked")
                old.close()  # the lock is free: the rejoin will take it
                armed.set()
                self.message("incoming", "cursor-build", "codex-build", kind="request")
                inserted.set()
                self.assertTrue(woke.wait(5), "the request did not wake the listener")
                outcome = []

                def rejoin():
                    try:
                        outcome.append(self.call(waiting, "huddle_join", meta={"threadId": THREAD_A}))
                    except Exception as error:
                        outcome.append(error)

                failing = types.SimpleNamespace(connect=lambda *a, **k: FailingCommit(sqlite3.connect(*a, **k)))
                with mock.patch.object(team, "sqlite3", failing):
                    joining = threading.Thread(target=rejoin)
                    joining.start()
                    joining.join(10)
                self.assertFalse(joining.is_alive())
                self.assertIsInstance(outcome[0], ToolError)
                deadline = time.monotonic() + 5
                while len(checked) < 2 and time.monotonic() < deadline:  # the gated check has returned
                    time.sleep(0.01)
                # Still validly held, waiting, under the original generation.
                self.assertIs(chat.seat, seat)
                self.assertIs(waiting._leases[seat.lease_file], original)
                self.assertEqual(self.record()[1], 0)
                self.assertEqual(self.seats()["codex-build"], seat.session)
                self.assertIs(chat.listener, listener)
                deadline = time.monotonic() + 3
                while not notified.called and time.monotonic() < deadline:
                    time.sleep(0.02)
                woken = notified.called
                self.message("unrelated", "codex-build", "cursor-build")  # diagnostic: another seat's mail
                deadline = time.monotonic() + 3
                while not notified.called and time.monotonic() < deadline:
                    time.sleep(0.02)
            self.assertTrue(woken, f"the queued request did not wake the waiting chat after its rejoin was rolled "
                                   f"back (snapshot was the rolled-back entry: {bool(seen) and seen[0] is not original}; "
                                   f"on_lost fired: {bool(lost)}; listener {listener.status}; "
                                   f"woken after an unrelated write: {notified.called})")
            self.assertEqual(notified.call_count, 1)

    # --- A rejoin that lands after check() decides to end the listener but before _run sets status='unavailable' keeps the dying listener: the join reports 'listening', the listener then exits, and requests wake nobody
    def test_a_rejoin_after_the_listener_decides_to_end_starts_a_new_listener(self):
        from agent_huddle import mail_events, mailbox_ops
        from agent_huddle.wake import listener_status
        notified = mock.Mock(return_value=True)
        real_wait, waits = mail_events.MailChanges.wait, queue.Queue()

        def counted_wait(changes, timeout=None):
            if threading.current_thread().name == "huddle-request-wake":
                waits.put(True)  # the listener is about to block for the next mailbox change
            return real_wait(changes, timeout)

        with mock.patch("agent_huddle.codex_wake.route", return_value=None), \
                mock.patch("agent_huddle.codex_wake.notify", notified), \
                mock.patch.object(mail_events.MailChanges, "wait", counted_wait):
            adapter = self.adapter(wake_on_request=True)
            meta = {"threadId": THREAD_A}
            self.call(adapter, "huddle_join", {"channel": "build"}, meta=meta)
            (chat,) = adapter._chats.values()
            listener = chat.listener
            self.assertTrue(waits.get(timeout=5), "the listener never settled into its wait")
            worker = next(thread for thread in adapter._wake_threads if thread.is_alive())
            real_check, refused, resume = listener.check, threading.Event(), threading.Event()

            def preempted_after_refusal(seconds, connection):
                try:
                    return real_check(seconds, connection)
                except ValueError:
                    refused.set()  # check() decided to end the listener; _run has not set "unavailable" yet
                    resume.wait(5)
                    raise

            listener.check = preempted_after_refusal  # _run looks the attribute up on every pass
            with mock.patch.object(mailbox_ops, "channel_seats", return_value={}):  # a roster edit, as above
                self.message("poke", "cursor-build", "codex-build")
                self.assertTrue(refused.wait(5), "the listener's read was never refused")
            # The roster is back. The chat joins again, which restarts a listener only if it reads unavailable.
            receipt = self.call(adapter, "huddle_join", {"channel": "build"}, meta=meta)
            resume.set()
            worker.join(5)
            self.assertFalse(worker.is_alive())
            # The chat validly holds its seat: its lease, its seat row, and a roster that lists it.
            self.assertIsNotNone(chat.seat)
            self.assertEqual(adapter._lease_state(chat.seat), "held")
            self.assertEqual(self.seats().get("codex-build"), chat.seat.session)
            self.message("incoming", "cursor-build", "codex-build", kind="request")
            deadline = time.monotonic() + 3
            while not notified.called and time.monotonic() < deadline:
                time.sleep(0.02)
            current = chat.listener
            self.assertEqual((receipt["request_wake"], None if current is None else current.status,
                              notified.call_count, listener_status(self.root, "demo", "codex-build", self.env)),
                             ("listening", "listening", 1, "armed"),
                             "the rejoin reported listening, but its listener ended and the request woke nobody")

    # --- One read of a half-saved config.json counts as a same-generation refusal and ends the listener permanently, though the seat is listed before and after the save
    def test_a_config_read_mid_save_keeps_the_listener_of_a_seat_that_stays_listed(self):
        from agent_huddle import mail_events
        from agent_huddle.wake import listener_status
        notified = mock.Mock(return_value=True)
        real_wait, waits = mail_events.MailChanges.wait, queue.Queue()

        def counted_wait(changes, timeout=None):
            if threading.current_thread().name == "huddle-request-wake":
                waits.put(True)  # the listener is about to block for the next mailbox change
            return real_wait(changes, timeout)

        with mock.patch("agent_huddle.codex_wake.route", return_value=None), \
                mock.patch("agent_huddle.codex_wake.notify", notified), \
                mock.patch.object(mail_events.MailChanges, "wait", counted_wait):
            adapter = self.adapter(wake_on_request=True)
            meta = {"threadId": THREAD_A}
            self.call(adapter, "huddle_join", {"channel": "build"}, meta=meta)
            (chat,) = adapter._chats.values()
            listener = chat.listener
            self.assertTrue(waits.get(timeout=5), "the listener never settled into its wait")
            config = self.root / "config.json"
            content = config.read_bytes()
            # An editor saving in place truncates, then writes. Mail lands in between.
            with open(config, "r+b") as handle:
                handle.truncate(0)
            self.message("poke", "cursor-build", "codex-build")
            deadline = time.monotonic() + 3
            while listener.status not in ("unavailable", "retrying") and time.monotonic() < deadline:
                time.sleep(0.02)  # the listener has read the half-saved file
            self.assertIn(listener.status, ("unavailable", "retrying"), "the poke did not reach the listener")
            with open(config, "r+b") as handle:
                handle.write(content)  # the save completes: the same roster, the seat still listed
            self.assertEqual(config.read_bytes(), content)
            # The chat validly holds its seat throughout.
            self.assertIsNotNone(chat.seat)
            self.assertEqual(adapter._lease_state(chat.seat), "held")
            self.assertEqual(self.seats().get("codex-build"), chat.seat.session)
            self.message("incoming", "cursor-build", "codex-build", kind="request")
            deadline = time.monotonic() + 3
            while not notified.called and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertEqual((listener.status, notified.call_count,
                              listener_status(self.root, "demo", "codex-build", self.env)),
                             ("listening", 1, "armed"),
                             "one read of a half-saved config ended the listener for good")

    def test_a_seat_released_while_its_config_is_unreadable_frees_its_listener(self):
        from agent_huddle import mail_events
        from agent_huddle.leases import release_seat
        from agent_huddle.wake import listener_status
        real_wait = mail_events.MailChanges.wait
        settled, armed, woke, resume = (threading.Event() for _ in range(4))

        def gated_wait(changes, timeout=None):
            listening = threading.current_thread().name == "huddle-request-wake"
            if listening:
                settled.set()
            changed = real_wait(changes, timeout)
            if listening and changed and armed.is_set() and not woke.is_set():
                woke.set()  # the listener has seen the mailbox change and has not read it yet
                resume.wait(5)
            return changed

        with mock.patch("agent_huddle.codex_wake.route", return_value=None), \
                mock.patch.object(mail_events.MailChanges, "wait", gated_wait):
            adapter = self.adapter(wake_on_request=True)
            self.call(adapter, "huddle_join", {"channel": "build"}, meta={"threadId": THREAD_A})
            (chat,) = adapter._chats.values()
            listener = chat.listener
            (worker,) = adapter._wake_threads
            self.assertTrue(settled.wait(5), "the listener never settled into its wait")
            armed.set()
            self.message("poke", "cursor-build", "codex-build")
            self.assertTrue(woke.wait(5), "the poke did not reach the listener")
            config = self.root / "config.json"
            content = config.read_bytes()
            release_seat(self.root, "demo", "codex-build", yes=True)
            config.write_bytes(b"")  # the operator released the seat; config.json is mid-save as the listener reads
            self.addCleanup(config.write_bytes, content)
            resume.set()
            worker.join(5)  # status turns unavailable before the worker leaves its listener lease
            self.assertFalse(worker.is_alive())
            # The unreadable file must not keep a released seat's listener retrying with its lock held.
            self.assertEqual((listener.status, chat.seat, listener_status(self.root, "demo", "codex-build", self.env)),
                             ("unavailable", None, "unarmed"))
            lease = Lease.try_acquire(lease_path(self.root, "demo", "codex-build"))  # the seat's OS lock is free
            self.assertIsNotNone(lease)
            lease.close()

    def test_a_local_join_that_finishes_after_shutdown_starts_no_listener(self):
        from agent_huddle import adapter as adapter_module
        from agent_huddle.wake import listener_status
        adapter = self.adapter(wake_on_request=True)
        real, identities = adapter_module.team_join_registration, []

        def join_then_close(*args, **kwargs):  # close() runs on another call's thread right after the claim
            result = real(*args, **kwargs)
            identities.append(result["identity"])
            adapter.close()
            return result

        with mock.patch.object(adapter_module, "team_join_registration", side_effect=join_then_close), \
                mock.patch("agent_huddle.codex_wake.route", return_value=None):
            self.assertIn("shutting down", self.failure(adapter, "huddle_join", meta={"threadId": THREAD_A}))
        self.assertFalse([thread for thread in adapter._wake_threads if thread.is_alive()])
        self.assertEqual(listener_status(self.root, "demo", identities[0], self.env), "unarmed")

    def test_close_drains_a_listener_that_left_while_holding_its_cursor_lock(self):
        from agent_huddle.wake import WakeCursor
        adapter = self.adapter(wake_on_request=True)
        meta = {"threadId": THREAD_A}
        locked, release = threading.Event(), threading.Event()

        def read_cursor(cursor):
            locked.set()  # deliver() already holds this seat's cursor file open.
            release.wait(3)
            return None

        with mock.patch.object(WakeCursor, "read", read_cursor):
            receipt = self.call(adapter, "huddle_join", meta=meta)
            try:
                self.assertTrue(locked.wait(2))
                self.call(adapter, "huddle_leave", meta=meta)
                closer = threading.Thread(target=adapter.close)
                closer.start()
                self.assertTrue(adapter._closing.wait(2))
                closer.join(0.05)
                self.assertTrue(closer.is_alive())
            finally:
                release.set()
            closer.join(2)
            self.assertFalse(closer.is_alive())
        cursor = WakeCursor.for_seat(self.root, "demo", receipt["identity"], self.env)
        lease = Lease.try_acquire(cursor.path.with_suffix(".lock"))
        self.assertIsNotNone(lease)
        lease.close()

    def test_wake_needs_claude_opt_in_and_a_socket_and_token(self):
        from agent_huddle import adapter as module
        with mock.patch.object(module, "serve_stdio"), mock.patch.object(threading.Thread, "start") as start:
            for options in ({}, {"wake": True}):
                with self.subTest(options=options):
                    self.adapter(host="claude-code", **options).serve()
            start.assert_not_called()
        with self.assertRaisesRegex(ValueError, "claude-code"):
            self.adapter(wake=True)

    def test_only_writes_renew_a_joined_seat(self):
        adapter = self.adapter()
        meta = {"threadId": "thread-a"}
        self.call(adapter, "huddle_join", meta=meta)
        self.message("m-1", "cursor-build", "codex-build")
        for name, arguments in (("huddle_info", {}), ("huddle_channels", {}), ("huddle_inbox", {}),
                                ("huddle_read", {"message_id": "m-1"}),
                                ("huddle_ack", {"message_id": "m-1", "state": "received"}),
                                ("huddle_wait", {"seconds": 0.1}),
                                ("huddle_send", {"recipient_role": "cursor", "message_id": "m-2", "body": "hi"}),
                                ("huddle_withdraw", {"message_id": "m-2"})):
            with self.subTest(name=name):
                self.age(300)
                previous = self.record()
                before = time.time()
                self.call(adapter, name, arguments, meta)
                if name in READ_ONLY:
                    self.assertEqual(self.record(), previous)
                else:
                    self.assertGreaterEqual(self.record()[0], before)

    def test_a_quiet_holder_keeps_its_seat_as_long_as_the_os_lock_is_held(self):
        holder, other = self.adapter(), self.adapter()
        self.call(holder, "huddle_join", meta={"threadId": "thread-a"})
        self.age(86400)
        for contender in (holder, other):
            self.assertIn("held", self.failure(contender, "huddle_join", meta={"threadId": "thread-b"}))
        self.assertEqual(self.seats(), {"codex-build": derived(self.key_file.read_bytes(), "codex", "thread-a")})

    def test_owner_release_allows_a_waiting_holder_to_rejoin_and_claim_the_freed_lock(self):
        from agent_huddle.leases import release_seat
        old, waiting, other = self.adapter(), self.adapter(), self.adapter()
        a, b, c = ({"threadId": k} for k in ("thread-a", "thread-b", "thread-c"))
        self.call(old, "huddle_join", meta=a)
        release_seat(self.root, "demo", "codex-build", yes=True)
        self.assertEqual(self.call(waiting, "huddle_join", meta=b)["status"], "joined")
        self.assertEqual(self.call(waiting, "huddle_join", meta=b)["status"], "already_joined")
        self.assertEqual(self.call(waiting, "huddle_info", meta=b)["joined"]["lease"], "waiting")
        self.age(86400)
        self.assertIn("held", self.failure(other, "huddle_join", meta=c))
        self.assertIsNone(self.call(old, "huddle_info", meta=a)["joined"])
        self.assertIn("held", self.failure(other, "huddle_join", meta=c))
        self.assertEqual(self.call(waiting, "huddle_join", meta=b)["status"], "already_joined")
        self.assertEqual(self.call(waiting, "huddle_info", meta=b)["joined"]["lease"], "held")
        self.assertEqual(self.record()[1], 1)

    def test_two_processes_of_a_waiting_chat_cannot_both_claim_its_registration(self):
        from agent_huddle import adapter as module
        from agent_huddle.leases import release_seat
        former, waiting, duplicate = self.adapter(), self.adapter(), self.adapter()
        a, b = {"threadId": "thread-a"}, {"threadId": "thread-b"}
        self.call(former, "huddle_join", meta=a)
        release_seat(self.root, "demo", "codex-build", yes=True)
        self.call(waiting, "huddle_join", meta=b)
        with mock.patch.object(module, "_REATTACH", 0):
            self.assertIn("held", self.failure(duplicate, "huddle_join", meta=b))
        self.assertEqual(self.call(waiting, "huddle_join", meta=b)["status"], "already_joined")

    def test_release_returns_only_public_holder_metadata_and_keeps_mail(self):
        from agent_huddle.leases import release_seat
        holder = self.adapter()
        self.call(holder, "huddle_join", meta={"threadId": "thread-a"})
        self.message("owner-mail", "cursor-build", "codex-build")
        written, _ = self.record()
        for yes in (False, True):
            self.assertEqual(release_seat(self.root, "demo", "codex-build", yes=yes),
                             {"project": "demo", "seat": "codex-build", "held": True, "host": "codex",
                              "role": "codex", "last_write": written, "released": yes, "dry_run": not yes})
        self.assertEqual(self.owners(), {})
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT message_id FROM messages").fetchall(), [("owner-mail",)])

    def test_a_legacy_cli_seat_can_be_released_without_upgrading_the_store(self):
        from agent_huddle.leases import release_seat
        team_join_registration(self.registration, "codex", "cli-session", "build")
        self.as_050()
        for yes in (False, True):
            result = release_seat(self.root, "demo", "codex-build", yes=yes)
            self.assertIsNone(result["last_write"])
            self.assertEqual(result["released"], yes)
        self.assertEqual(self.seats(), {})
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db:
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='adapter_seats'").fetchone())

    def test_channel_discovery_respects_a_quiet_lock_and_retries_a_delayed_release(self):
        from agent_huddle import adapter as module
        workspace = self.top / "undefaulted"
        workspace.mkdir()
        bind(workspace, self.root, "demo", None, {})
        old, new = (self.adapter(cwd=str(workspace)) for _ in range(2))
        a, b = {"threadId": "thread-a"}, {"threadId": "thread-b"}
        self.call(old, "huddle_join", {"channel": "build"}, a)
        self.age(86400)
        with mock.patch.object(module, "_TAKEOVER", 0):
            self.assertIn("no vacant channel", self.failure(new, "huddle_join", meta=b))
        released = threading.Timer(0.1, old.close)
        released.start()
        self.addCleanup(released.join)
        with mock.patch.object(module, "_TAKEOVER", 2):
            taken = self.call(new, "huddle_join", meta=b)
        self.assertEqual((taken["selection"], taken["identity"]), ("waiting", "codex-build"))
        self.assertEqual(self.record()[1], 1)

    def test_channel_discovery_ignores_a_released_waiter_still_cached_by_this_adapter(self):
        from agent_huddle.leases import release_seat
        workspace = self.top / "undefaulted"
        workspace.mkdir()
        bind(workspace, self.root, "demo", None, {})
        initial, multi_chat, latest = (self.adapter(cwd=str(workspace)) for _ in range(3))
        a, b, c, d = ({"threadId": k} for k in ("a", "b", "c", "d"))
        self.call(initial, "huddle_join", {"channel": "build"}, a)
        release_seat(self.root, "demo", "codex-build", yes=True)
        self.call(multi_chat, "huddle_join", {"channel": "build"}, b)
        self.assertEqual(self.record()[1], 0)
        release_seat(self.root, "demo", "codex-build", yes=True)
        initial.close()
        self.call(latest, "huddle_join", {"channel": "build"}, c)
        latest.close()
        self.assertEqual(self.call(multi_chat, "huddle_join", meta=d)["identity"], "codex-build")

    def test_a_takeover_waits_a_few_seconds_for_windows_to_free_a_dead_holders_lock(self):
        # Windows frees the lock of a process that died "eventually"; a takeover retries instead of failing at once.
        from agent_huddle import adapter as module
        dead = self.adapter()
        self.call(dead, "huddle_join", meta={"threadId": "thread-a"})
        dead.close()
        lingering = Lease.try_acquire(lease_path(self.root, "demo", "codex-build"))
        self.addCleanup(lingering.close)
        freed = threading.Timer(0.5, lingering.close)
        freed.start()
        self.addCleanup(freed.cancel)
        with mock.patch.object(module, "_TAKEOVER", 3.0):
            taken = self.call(self.adapter(), "huddle_join", meta={"threadId": "thread-b"})
        self.assertEqual((taken["status"], taken["identity"]), ("joined", "codex-build"))
        self.assertEqual(self.record()[1], 1)

    def test_doctor_and_backup_accept_a_store_with_adapter_seats(self):
        from agent_huddle.diagnostics import doctor
        from agent_huddle.snapshot import backup
        self.call(self.adapter(), "huddle_join", meta={"threadId": "thread-a"})
        self.assertTrue(doctor(self.root)["ready"])
        self.assertTrue(backup(self.root, self.top / "snapshot")["verified"])
        with closing(sqlite3.connect(self.top / "snapshot" / "mailbox.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT identity, role FROM adapter_seats").fetchall(), [("codex-build", "codex")])

    def test_leave_releases_the_seat_and_its_lease(self):
        adapter = self.adapter()
        self.call(adapter, "huddle_join", meta={"threadId": "thread-a"})
        path = lease_path(self.root, "demo", "codex-build")
        self.assertIsNone(Lease.try_acquire(path))
        self.assertEqual(self.call(adapter, "huddle_leave", meta={"threadId": "thread-a"}),
                         {"identity": "codex-build", "left": True})
        self.assertEqual(self.seats(), {})
        lease = Lease.try_acquire(path)
        self.assertIsNotNone(lease)
        lease.close()
        self.assertIn("huddle_join", self.failure(adapter, "huddle_inbox", meta={"threadId": "thread-a"}))
        self.assertIn("huddle_join", self.failure(adapter, "huddle_leave", meta={"threadId": "thread-a"}))

    def test_read_overlapping_a_waiting_rejoin_preserves_the_committed_lease(self):
        from concurrent.futures import ThreadPoolExecutor, wait
        from agent_huddle import adapter as module
        adapter, meta = self.adapter(), {"threadId": "rejoining"}
        former = Lease.try_acquire(lease_path(self.root, "demo", "codex-build"))
        self.addCleanup(former.close)
        self.call(adapter, "huddle_join", meta=meta)
        former.close()
        join, active = module.team_join_registration, adapter._active
        checking, reads = threading.Event(), []

        def read(chat):
            checking.set()
            return active(chat)

        with ThreadPoolExecutor(max_workers=1) as pool:
            def concurrent_join(*args, lease_claim, **kwargs):
                def claim(*args):
                    lease_claim(*args)
                    reads.append(pool.submit(self.call, adapter, "huddle_info", meta=meta))
                    self.assertTrue(checking.wait(5))
                    # Allow the read to finish against the old database or to wait for this commit.
                    wait(reads, timeout=0.2)
                return join(*args, lease_claim=claim, **kwargs)

            with mock.patch.object(module, "team_join_registration", concurrent_join), mock.patch.object(
                    adapter, "_active", read):
                self.assertEqual(self.call(adapter, "huddle_join", meta=meta)["status"], "already_joined")
        self.assertIsNotNone(reads[0].result()["joined"])
        self.assertEqual(self.call(adapter, "huddle_info", meta=meta)["joined"]["lease"], "held")
        self.assertIsNone(Lease.try_acquire(lease_path(self.root, "demo", "codex-build")))

    def test_committed_leave_cleanup_preserves_a_same_chat_rejoin(self):
        from agent_huddle import adapter as module
        adapter, meta = self.adapter(), {"threadId": "thread-a"}
        self.call(adapter, "huddle_join", meta=meta)
        leave = module.team_leave_registration

        def rejoin_before_cleanup(*args, after_commit, **kwargs):
            def committed():
                self.assertEqual(self.call(adapter, "huddle_join", meta=meta)["status"], "joined")
                after_commit()
            return leave(*args, after_commit=committed, **kwargs)

        with mock.patch.object(module, "team_leave_registration", rejoin_before_cleanup):
            self.call(adapter, "huddle_leave", meta=meta)
        self.assertEqual(self.call(adapter, "huddle_info", meta=meta)["joined"],
                         {"identity": "codex-build", "channel": "build", "lease": "held"})
        self.assertEqual(self.call(adapter, "huddle_leave", meta=meta)["left"], True)

    def test_waiting_process_cannot_leave_a_resumed_sessions_new_seat(self):
        from agent_huddle import adapter as module
        waiting, resumed, meta = self.adapter(), self.adapter(), {"threadId": "resuming"}
        former = Lease.try_acquire(lease_path(self.root, "demo", "codex-build"))
        self.addCleanup(former.close)
        self.call(waiting, "huddle_join", meta=meta)
        former.close()
        leave = module.team_leave_registration

        def resume_after_preflight(*args, **kwargs):
            self.call(resumed, "huddle_join", meta=meta)
            return leave(*args, **kwargs)

        with mock.patch.object(module, "team_leave_registration", resume_after_preflight):
            self.assertIn("no longer holds", self.failure(waiting, "huddle_leave", meta=meta))
        self.assertEqual(self.call(resumed, "huddle_info", meta=meta)["joined"]["lease"], "held")

    def test_failed_write_does_not_publish_a_waiting_seats_lease(self):
        waiting, meta = self.adapter(), {"threadId": "next"}
        path = lease_path(self.root, "demo", "codex-build")
        former = Lease.try_acquire(path)  # a released registration whose process still holds the OS lock
        self.addCleanup(former.close)
        self.call(waiting, "huddle_join", meta=meta)
        former.close()
        send = {"recipient_role": "cursor", "message_id": "message", "body": "hello"}
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3", isolation_level=None)) as db:
            db.execute("CREATE TABLE test_parents(id INTEGER PRIMARY KEY)")
            db.execute("CREATE TABLE test_children(parent INTEGER REFERENCES test_parents(id) "
                       "DEFERRABLE INITIALLY DEFERRED)")
            for failure in ("SELECT RAISE(ABORT,'failed heartbeat')", "INSERT INTO test_children VALUES(1)"):
                with self.subTest(failure=failure):
                    db.execute("CREATE TRIGGER fail_update AFTER UPDATE OF last_seen ON adapter_seats "
                               "BEGIN " + failure + "; END")
                    self.failure(waiting, "huddle_send", send, meta)
                    db.execute("DROP TRIGGER fail_update")
                    self.assertEqual(db.execute("SELECT count(*) FROM messages").fetchone(), (0,))
                    self.assertEqual(self.record()[1], 0)
                    self.assertEqual(self.call(waiting, "huddle_info", meta=meta)["joined"],
                                     {"identity": "codex-build", "channel": "build", "lease": "waiting"})
                    available = Lease.try_acquire(path)
                    self.assertIsNotNone(available)
                    available.close()
        self.assertEqual(self.call(waiting, "huddle_send", send, meta)["state"], "queued")
        self.assertEqual(self.call(waiting, "huddle_info", meta=meta)["joined"]["lease"], "held")

    def test_replaced_waiting_process_checks_a_same_sessions_lock_inside_the_write(self):
        waiting, resumed, meta = self.adapter(), self.adapter(), {"threadId": "resuming"}
        former = Lease.try_acquire(lease_path(self.root, "demo", "codex-build"))
        self.addCleanup(former.close)
        self.call(waiting, "huddle_join", meta=meta)
        former.close()
        joined = waiting._joined

        def resume_after_preflight(call_meta):
            seat = joined(call_meta)
            self.call(resumed, "huddle_join", meta=meta)
            return seat

        with mock.patch.object(waiting, "_joined", resume_after_preflight):
            problem = self.failure(waiting, "huddle_send",
                                   {"recipient_role": "cursor", "message_id": "old", "body": "hello"}, meta)
        self.assertIn("no longer holds", problem)
        self.assertIsNone(self.call(waiting, "huddle_info", meta=meta)["joined"])
        self.assertEqual(self.call(resumed, "huddle_info", meta=meta)["joined"]["lease"], "held")
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM messages").fetchone(), (0,))

    def test_leave_frees_the_lease_of_a_seat_removed_outside_the_adapter(self):
        # Found by Codex: a leave that found its seat row gone kept the lease, so no other chat could take the seat.
        from agent_huddle import adapter as module
        adapter, thread = self.adapter(), {"threadId": "thread-a"}
        path = lease_path(self.root, "demo", "codex-build")

        def cli_leave(*_):  # as `agent-huddle leave` with the chat's session
            box = Mailbox(self.root, load_configuration(self.root))
            try:
                box.membership("demo", "codex", "build", derived(self.key_file.read_bytes(), "codex", "thread-a"),
                               leave=True)
            finally:
                box.close()

        real = module.team_leave_registration
        for when in ("before the call", "during the call"):
            with self.subTest(when=when):
                self.call(adapter, "huddle_join", meta=thread)
                self.assertIsNone(Lease.try_acquire(path))
                if when == "before the call":
                    cli_leave()
                    self.failure(adapter, "huddle_leave", meta=thread)
                else:  # after huddle_leave has found its seat, before its own leave runs
                    with mock.patch.object(module, "team_leave_registration",
                                           lambda *args, **kwargs: cli_leave() or real(*args, **kwargs)):
                        self.failure(adapter, "huddle_leave", meta=thread)
                self.assertEqual(self.seats(), {})
                lease = Lease.try_acquire(path)
                self.assertIsNotNone(lease, "the lease outlived its seat")
                lease.close()
                self.assertIn("huddle_join", self.failure(adapter, "huddle_inbox", meta=thread))

    def test_a_join_that_meets_the_shutdown_takes_no_seat_and_keeps_no_lease(self):
        adapter = self.adapter()
        real = Lease.try_acquire.__func__

        def closing_meanwhile(cls, path):  # the adapter closes while the join is taking the lease
            adapter.close()
            return real(cls, path)

        with mock.patch.object(Lease, "try_acquire", classmethod(closing_meanwhile)):
            self.assertIn("shutting down", self.failure(adapter, "huddle_join", meta={"threadId": "thread-a"}))
        self.assertEqual((self.seats(), self.owners()), ({}, {}))
        lease = Lease.try_acquire(lease_path(self.root, "demo", "codex-build"))
        self.assertIsNotNone(lease, "the join kept the lease after the adapter closed")
        lease.close()

    def test_serve_releases_every_lease_when_stdin_ends(self):
        adapter = self.adapter()
        read, write = os.pipe()
        stdin = os.fdopen(read, "rb", buffering=0)
        self.addCleanup(stdin.close)
        lines = queue.Queue()
        stdout = type("Lines", (), {"write": lambda self, data: lines.put(data), "flush": lambda self: None})()
        server = threading.Thread(target=adapter.serve, kwargs={"stdin": stdin, "stdout": stdout}, daemon=True)
        server.start()
        calls = [{"jsonrpc": "2.0", "id": 1, "method": "initialize",
                  "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}},
                 {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                  "params": {"name": "huddle_join", "arguments": {}, "_meta": {"threadId": "thread-a"}}}]
        os.write(write, "".join(json.dumps(call) + "\n" for call in calls).encode())
        replies = {}
        while len(replies) < 2:
            reply = json.loads(lines.get(timeout=5))
            replies[reply["id"]] = reply
        self.assertIs(replies[2]["result"]["isError"], False, replies[2])
        path = lease_path(self.root, "demo", "codex-build")
        self.assertIsNone(Lease.try_acquire(path))
        os.close(write)
        server.join(5)
        self.assertFalse(server.is_alive(), "serve() did not return at stdin EOF")
        lease = Lease.try_acquire(path)
        self.assertIsNotNone(lease, "the lease was still held after serve() returned")
        lease.close()
        self.assertEqual(self.seats(), {"codex-build": derived(self.key_file.read_bytes(), "codex", "thread-a")})

    def test_wait_is_capped_at_45_seconds_and_returns_at_once_for_queued_mail(self):
        adapter = self.adapter()
        (wait,) = [tool for tool in adapter.tools() if tool.name == "huddle_wait"]
        self.assertEqual(wait.input_schema["properties"]["seconds"]["maximum"], 45)
        for seconds in (46, 0, -1, True, "5"):
            with self.subTest(seconds=seconds):
                self.failure(adapter, "huddle_wait", {"seconds": seconds}, {"threadId": "thread-a"})
        self.call(adapter, "huddle_join", meta={"threadId": "thread-a"})
        started = time.monotonic()
        quiet = self.call(adapter, "huddle_wait", {"seconds": 0.3}, {"threadId": "thread-a"})
        self.assertGreaterEqual(time.monotonic() - started, 0.3)
        self.assertEqual((quiet["messages"], quiet["timed_out"]), ([], True))
        self.message("m-1", "cursor-build", "codex-build")
        started = time.monotonic()
        woken = self.call(adapter, "huddle_wait", {"seconds": 45}, {"threadId": "thread-a"})
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(([m["message_id"] for m in woken["messages"]], woken["timed_out"]), (["m-1"], False))
        self.assertNotIn("hello", json.dumps(woken))

    def test_wait_skips_queued_mail_that_has_expired(self):
        adapter = self.adapter()
        self.call(adapter, "huddle_join", meta={"threadId": "thread-a"})
        self.message("m-1", "cursor-build", "codex-build")
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db, db:  # it can no longer be claimed
            db.execute("UPDATE messages SET expires_at=? WHERE message_id='m-1'", (time.time() - 1,))
        quiet = self.call(adapter, "huddle_wait", {"seconds": 0.3}, {"threadId": "thread-a"})
        self.assertEqual((quiet["messages"], quiet["timed_out"]), ([], True))

    def test_read_is_one_escaped_json_line_with_no_structured_copy(self):
        from agent_huddle.mcp_stdio import _Server
        adapter = self.adapter()
        self.call(adapter, "huddle_join", meta={"threadId": "thread-a"})
        self.message("m-1", "cursor-build", "codex-build", body="one\ntwo three\x85four")
        (read,) = [tool for tool in adapter.tools() if tool.name == "huddle_read"]
        result = _Server.outcome(read, {"message_id": "m-1"}, {"threadId": "thread-a"})
        self.assertNotIn("structuredContent", result)
        (content,) = result["content"]
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db:
            from agent_huddle.cli import MESSAGE_COLUMNS, Message
            stored = Message(*db.execute(f"SELECT {MESSAGE_COLUMNS} FROM messages").fetchone())
        self.assertEqual(content["text"], json_line(stored.payload(), readable=True))
        self.assertEqual(len(content["text"].splitlines()), 1)
        self.assertNotIn(" ", content["text"])
        self.assertEqual(json.loads(content["text"])["body"], "one\ntwo three\x85four")
        # Another seat's message and a missing one answer alike.
        self.message("m-2", "codex-build", "cursor-build")
        self.assertEqual(self.failure(adapter, "huddle_read", {"message_id": "m-2"}, {"threadId": "thread-a"}),
                         "message unavailable")
        self.assertEqual(self.failure(adapter, "huddle_read", {"message_id": "m-3"}, {"threadId": "thread-a"}),
                         "message unavailable")

    def test_send_inbox_read_and_ack_act_for_the_calling_chat_seat(self):
        codex, cursor = self.adapter(), self.adapter(host="cursor")
        self.call(codex, "huddle_join", meta={"threadId": "thread-a"})
        self.assertEqual(self.call(cursor, "huddle_join")["identity"], "cursor-build")
        sent = self.call(codex, "huddle_send", {"recipient_role": "cursor", "message_id": "m-1", "body": "please"},
                         {"threadId": "thread-a"})
        self.assertEqual((sent["recipient"], sent["state"], sent["recipient_seat"]), ("cursor-build", "queued", "held"))
        self.assertIn("huddle_join", self.failure(codex, "huddle_inbox", meta={"threadId": "thread-b"}))
        inbox = self.call(cursor, "huddle_inbox")
        self.assertEqual([m["message_id"] for m in inbox["messages"]], ["m-1"])
        self.assertNotIn("please", json.dumps(inbox))
        self.assertEqual(json.loads(self.call(cursor, "huddle_read", {"message_id": "m-1"}))["body"], "please")
        for state in ("received", "running", "completed"):
            self.assertEqual(self.call(cursor, "huddle_ack", {"message_id": "m-1", "state": state})["state"], state)
        self.assertEqual(self.failure(codex, "huddle_ack", {"message_id": "m-1", "state": "failed"},
                                      {"threadId": "thread-a"}), "message unavailable")
        self.assertEqual(self.call(cursor, "huddle_inbox")["messages"], [])

    def test_kinds_and_withdraw_work_as_in_the_cli(self):
        # Found by Codex: the adapter had neither, and listed a withdrawn message as open work.
        codex, cursor = self.adapter(), self.adapter(host="cursor")
        thread = {"threadId": "thread-a"}
        self.call(codex, "huddle_join", meta=thread)
        self.call(cursor, "huddle_join")
        for message_id, kind in (("ask", "request"), ("fyi", "note"), ("job", None), ("oops", None)):
            sent = self.call(codex, "huddle_send", {"recipient_role": "cursor", "message_id": message_id,
                                                    "body": "text", **({"kind": kind} if kind else {})}, thread)
            self.assertEqual(sent["kind"], kind or "handoff")
        self.assertIn("kind must be", self.failure(codex, "huddle_send", {
            "recipient_role": "cursor", "message_id": "bad", "body": "text", "kind": "chore"}, thread))
        self.assertEqual(self.failure(cursor, "huddle_withdraw", {"message_id": "oops"}), "message unavailable")
        for _ in range(2):  # a repeat is harmless
            self.assertEqual(self.call(codex, "huddle_withdraw", {"message_id": "oops"}, thread),
                             {"message_id": "oops", "state": "withdrawn"})
        listed = {"ask": "request", "fyi": "note", "job": "handoff"}
        self.assertEqual({m["message_id"]: m["kind"] for m in self.call(cursor, "huddle_inbox")["messages"]}, listed)
        self.assertEqual({m["message_id"]: m["kind"] for m in self.call(cursor, "huddle_wait", {"seconds": 1})
                          ["messages"]}, listed)
        self.assertEqual(json.loads(self.call(cursor, "huddle_read", {"message_id": "oops"}))["state"], "withdrawn")
        self.assertIn("withdrawn", self.failure(cursor, "huddle_ack", {"message_id": "oops", "state": "received"}))
        self.assertEqual(self.call(cursor, "huddle_ack", {"message_id": "fyi", "state": "completed"})["state"],
                         "completed")
        for state in ("received", "running"):
            self.call(cursor, "huddle_ack", {"message_id": "ask", "state": state})
        self.assertEqual(self.failure(cursor, "huddle_ack", {"message_id": "ask", "state": "completed"}),
                         "message ask is a request: answer it with huddle_send with reply_to=ask and complete=true, "
                         "or huddle_ack failed")
        self.call(cursor, "huddle_send", {"recipient_role": "codex", "message_id": "re-ask", "body": "because",
                                          "reply_to": "ask", "complete": True})
        self.assertEqual(json.loads(self.call(cursor, "huddle_read", {"message_id": "ask"}))["state"], "completed")
        self.assertEqual(self.failure(cursor, "huddle_withdraw", {"message_id": "re-ask"}),
                         "cannot withdraw: this reply completed the message it answers")
        for state in ("received", "running"):
            self.call(cursor, "huddle_ack", {"message_id": "job", "state": state})
        self.assertIn("cannot withdraw: the message is already running",
                      self.failure(codex, "huddle_withdraw", {"message_id": "job"}, thread))

    def test_read_hides_a_finished_or_withdrawn_message_a_day_after_its_last_change(self):
        adapter = self.adapter()
        self.call(adapter, "huddle_join", meta={"threadId": "thread-a"})
        for state in ("completed", "failed", "withdrawn"):
            with self.subTest(state=state):
                self.message(state, "cursor-build", "codex-build", state=state)
                self.assertEqual(json.loads(self.call(adapter, "huddle_read", {"message_id": state},
                                                      {"threadId": "thread-a"}))["state"], state)
                with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db, db:  # its body not yet retired
                    db.execute("UPDATE messages SET updated_at=? WHERE message_id=?", (time.time() - 86400, state))
                self.assertEqual(self.failure(adapter, "huddle_read", {"message_id": state}, {"threadId": "thread-a"}),
                                 "message unavailable")

    def test_no_tool_takes_a_session_root_key_or_take_over_and_unknown_arguments_are_refused(self):
        adapter = self.adapter()
        for tool in adapter.tools():
            self.assertTrue(RESERVED.isdisjoint(tool.input_schema.get("properties", {})), tool.name)
        for argument in sorted(RESERVED):
            with self.subTest(argument=argument):
                self.assertIn("unexpected argument",
                              self.failure(adapter, "huddle_join", {argument: "x"}, {"threadId": "thread-a"}))
        self.assertIn("wrong type", self.failure(adapter, "huddle_join", {"channel": 5}, {"threadId": "thread-a"}))
        self.assertEqual(self.seats(), {})

    def test_role_comes_from_the_host_through_the_team_aliases(self):
        workspace = self.top / "aliased"
        workspace.mkdir()
        bind(workspace, self.root, "demo", "build", {"claude-code": "cursor"})
        adapter = self.adapter(host="claude-code", cwd=str(workspace))
        self.assertEqual(self.call(adapter, "huddle_info")["role"], "cursor")
        self.assertEqual(self.call(adapter, "huddle_join")["identity"], "cursor-build")

    def test_a_model_path_counts_only_when_the_host_gives_no_place(self):
        adapter = self.adapter(host="cursor", cwd="")
        self.assertIn("no usable workspace", self.failure(adapter, "huddle_join"))
        joined = self.call(adapter, "huddle_join", {"workspace": str(self.workspace)})
        self.assertEqual((joined["identity"], joined["workspace_source"]), ("cursor-build", "model"))
        hosted = self.adapter(host="codex", workspace=str(self.workspace))
        other = self.top / "unbound"
        other.mkdir()
        self.assertEqual(self.call(hosted, "huddle_info", {"workspace": str(other)})["workspace_source"],
                         "cursor_workspace")

    def test_several_vacant_channels_return_the_list_so_the_agent_asks_the_owner(self):
        workspace = self.top / "briefed"
        (workspace / ".agents" / "huddle").mkdir(parents=True)
        brief = {"version": 1, "purpose": "Test project.", "channels": [
            {"name": "build", "purpose": "Building."}, {"name": "review", "purpose": "Reviewing."}]}
        (workspace / ".agents" / "huddle" / "brief.json").write_text(json.dumps(brief), encoding="utf-8")
        bind(workspace, self.root, "demo", None, {})
        adapter = self.adapter(cwd=str(workspace))
        stop = self.call(adapter, "huddle_join", meta={"threadId": "thread-a"})
        self.assertEqual(stop["status"], "choose_channel")
        self.assertEqual([c["channel"] for c in stop["candidates"]], ["build", "review"])
        self.assertIn("owner", stop["next"])
        self.assertEqual(self.seats(), {})
        listing = self.call(adapter, "huddle_channels", meta={"threadId": "thread-a"})
        self.assertEqual((listing["project"], listing["role"], listing["default_channel"]), ("demo", "codex", None))
        self.assertEqual([(c["channel"], c["purpose"], c["held"]) for c in listing["channels"]],
                         [("build", "Building.", False), ("review", "Reviewing.", False)])
        self.call(adapter, "huddle_join", {"channel": "review"}, {"threadId": "thread-a"})
        listing = self.call(adapter, "huddle_channels", meta={"threadId": "thread-b"})
        self.assertEqual([(c["channel"], c["held"]) for c in listing["channels"]], [("build", False), ("review", True)])

    def test_channels_without_a_brief_lists_the_live_channels(self):
        adapter = self.adapter()
        self.assertEqual(self.call(adapter, "huddle_channels")["channels"], [])
        self.call(adapter, "huddle_join", meta={"threadId": "thread-a"})
        listing = self.call(adapter, "huddle_channels")
        self.assertEqual(listing["channels"], [{"channel": "build", "purpose": None, "held": True, "path_match": False}])
        self.assertEqual(listing["default_channel"], "build")


MACHINE = b"e2e-synthetic-private-machine-01"  # 32 bytes, so a leak of it as text is searchable too
THREAD_A, THREAD_B, THREAD_C = "e2e-private-thread-a7f1", "e2e-private-thread-b2c9", "e2e-private-thread-c5d3"
CLAUDE_CHAT = "e2e-private-claude-session-9e4b"


class _AdapterProcess:
    """One real `agent-huddle mcp` process. call() sends one request and reads its answer before the next.

    With roots (a list of folders), the client declares the roots capability and answers each roots/list request the
    adapter sends with them; self.asked counts those requests. Without, any request from the adapter fails the test."""

    def __init__(self, test, host, cwd, env, args=(), roots=None):
        self.test, self.mid, self.output, self.roots, self.asked = test, 0, [], roots, 0
        self.errors = tempfile.TemporaryFile(mode="w+t")
        self.child = subprocess.Popen([sys.executable, "-B", "-m", "agent_huddle", "mcp", "--host", host, *args],
                                      cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      stderr=self.errors, text=True, encoding="utf-8")
        self.guard = threading.Timer(30, self.child.kill)
        self.guard.start()
        test.addCleanup(self.stop)
        capabilities = {} if roots is None else {"roots": {"listChanged": True}}
        reply = self.request("initialize", {"protocolVersion": "2025-11-25", "capabilities": capabilities,
                                            "clientInfo": {"name": "e2e", "version": "0"}})
        test.assertEqual(reply["result"]["protocolVersion"], "2025-11-25")
        self.notify("notifications/initialized")

    def notify(self, method):
        self.child.stdin.write(json.dumps({"jsonrpc": "2.0", "method": method}) + "\n")
        self.child.stdin.flush()

    def request(self, method, params):
        self.mid += 1
        self.child.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.mid, "method": method, "params": params}) + "\n")
        self.child.stdin.flush()
        while True:
            line = self.child.stdout.readline()
            self.test.assertTrue(line, f"stdout closed before the answer to {method} (exit {self.child.poll()})")
            self.output.append(line)
            reply = json.loads(line)
            if "method" not in reply:
                break
            self.test.assertIsNotNone(self.roots, f"unexpected request from the adapter: {reply}")
            self.test.assertEqual(reply["method"], "roots/list")
            self.asked += 1
            self.child.stdin.write(json.dumps({"jsonrpc": "2.0", "id": reply["id"], "result": {
                "roots": [{"uri": Path(folder).as_uri()} for folder in self.roots]}}) + "\n")
            self.child.stdin.flush()
        self.test.assertEqual(reply["id"], self.mid)
        return reply

    def call(self, name, arguments=None, meta=None):
        """The tool's value, or its error text as an AssertionError-free ("error", text) pair."""
        result = self.request("tools/call", {"name": name, "arguments": arguments or {}, "_meta": meta or {}})["result"]
        text = result["content"][0]["text"]
        if result["isError"]:
            return ("error", text)
        return result.get("structuredContent", text)

    def stop(self):
        """End the process (stdin EOF, as a host does) and keep everything it wrote. Safe to call twice."""
        if self.child.stdout.closed:
            return self.stopped
        if self.child.poll() is None:
            self.child.stdin.close()
            try:
                self.child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.child.kill()
                self.child.wait()
        elif not self.child.stdin.closed:
            self.child.stdin.close()
        self.guard.cancel()
        self.output.append(self.child.stdout.read())
        self.child.stdout.close()
        self.errors.seek(0)
        error_text = self.errors.read()
        self.errors.close()
        self.stopped = "".join(self.output), error_text
        return self.stopped


class EndToEndTests(unittest.TestCase):
    """Real adapter processes over stdio: seats per chat, leases per process, mail between two adapters, and no
    key, machine secret or host chat ID in anything they print."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.top = top = Path(temp.name).resolve()
        self.workspace, self.root, home = top / "repo", top / "mail", top / "home"
        self.workspace.mkdir()
        home.mkdir()
        create_configuration(self.root, "demo", ["codex", "claude-code"])
        Mailbox(self.root, load_configuration(self.root)).close()
        bind(self.workspace, self.root, "demo", "build", {})
        self.env = private_env(home)
        key = Path(self.env["LOCALAPPDATA"] if os.name == "nt" else self.env["XDG_CONFIG_HOME"], "agent-huddle",
                   "machine.key")
        key.parent.mkdir(mode=0o700, parents=True)
        fd = os.open(key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(MACHINE)
        self.processes = []

    def start(self, host, *, cwd=None, args=(), roots=None, **extra):
        process = _AdapterProcess(self, host, self.workspace if cwd is None else cwd, {**self.env, **extra}, args,
                                  roots)
        self.processes.append(process)
        return process

    def folder(self, name, project="demo"):
        """A checkout bound to project demo in this mailbox, or to another project in a mailbox of its own."""
        folder = self.top / name
        folder.mkdir()
        root = self.root
        if project != "demo":
            root = self.top / f"mail-{project}"
            create_configuration(root, project, ["codex", "claude-code"])
            Mailbox(root, load_configuration(root)).close()
        bind(folder, root, project, "build", {})
        return folder

    def seats(self):
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db:
            return dict(db.execute("SELECT identity, session FROM seats WHERE project='demo'"))

    def assert_nothing_private_was_printed(self):
        printed = []
        for process in self.processes:
            output, errors = process.stop()
            self.assertEqual(errors, "")
            printed.append(output + errors)
        public = "".join(printed).casefold()
        chats = [("codex", THREAD_A), ("codex", THREAD_B), ("codex", THREAD_C), ("claude-code", CLAUDE_CHAT)]
        for secret in [THREAD_A, THREAD_B, THREAD_C, CLAUDE_CHAT, MACHINE.decode(), MACHINE.hex(),
                       base64.b64encode(MACHINE).decode(), *(derived(MACHINE, host, chat) for host, chat in chats),
                       *(hashlib.sha256(chat.encode()).hexdigest() for _, chat in chats)]:
            self.assertNotIn(secret.casefold(), public)

    @unittest.skipIf(os.name == "nt", "native Windows uses a named pipe")
    def test_opt_in_claude_wake_ignores_notes_and_delivers_only_the_request_without_reading_it(self):
        from test_wake import Inbox, NOTICE, environ
        socket_inbox = Inbox(self)
        receiver = self.start("claude-code", args=["--wake"], **environ(socket_inbox.path))
        receiver.call("huddle_join")
        sender = self.start("codex")
        meta = {"threadId": THREAD_A}
        sender.call("huddle_join", meta=meta)
        sender.call("huddle_send", {"recipient_role": "claude-code", "message_id": "quiet",
                                    "kind": "note", "body": "no answer needed"}, meta)
        self.assertEqual(socket_inbox.received(), [])
        sender.call("huddle_send", {"recipient_role": "claude-code", "message_id": "sender-chose-this", "kind": "request",
                                    "body": "sender-chose-the-body"}, meta)
        notices = socket_inbox.received(wait=2)
        self.assertEqual(len(notices), 1)
        auth, notice = [json.loads(line) for line in notices[0].splitlines()]
        self.assertEqual(auth["type"], "auth")
        self.assertEqual(notice["message"]["content"], NOTICE.format(identity="claude-code-build", channel="build"))
        inbox = receiver.call("huddle_inbox")
        self.assertEqual([(row["message_id"], row["state"]) for row in inbox["messages"]],
                         [("quiet", "queued"), ("sender-chose-this", "queued")])

    def test_two_threads_in_one_process_hold_two_seats(self):
        codex = self.start("codex")
        first = codex.call("huddle_join", meta={"threadId": THREAD_A})
        second = codex.call("huddle_join", {"channel": "review"}, {"threadId": THREAD_B})
        for receipt in (first, second):
            self.assertNotIn("watch_request_command", receipt)
        self.assertEqual((first["identity"], second["identity"]), ("codex-build", "codex-review"))
        self.assertEqual((first["identity_source"], second["identity_source"]), ("thread_meta", "thread_meta"))
        self.assertEqual(self.seats(), {"codex-build": derived(MACHINE, "codex", THREAD_A),
                                        "codex-review": derived(MACHINE, "codex", THREAD_B)})
        self.assertEqual(codex.call("huddle_info", meta={"threadId": THREAD_B})["joined"]["identity"], "codex-review")
        self.assert_nothing_private_was_printed()

    def test_the_clients_roots_come_before_every_folder_the_adapter_knows_of_itself(self):
        # Found by Codex: with roots naming "first" and a bound working folder "decoy", huddle_info chose the decoy.
        decoy = self.folder("decoy", project="other")
        meta = {"threadId": THREAD_A}
        for case, (host, args, extra) in {
                "working folder": ("codex", (), {}),
                "--workspace": ("codex", ("--workspace", str(decoy)), {}),
                "CLAUDE_PROJECT_DIR": ("claude-code", (), {"CLAUDE_PROJECT_DIR": str(decoy),
                                                          "CLAUDE_CODE_SESSION_ID": CLAUDE_CHAT})}.items():
            with self.subTest(case=case):
                listing = self.start(host, cwd=decoy, args=args, roots=[self.workspace], **extra)
                info = listing.call("huddle_info", meta=meta)
                self.assertEqual((info["project"], info["workspace"], info["workspace_source"]),
                                 ("demo", str(self.workspace), "roots"))
                self.assertEqual(listing.asked, 1)
                plain = self.start(host, cwd=decoy, args=args, **extra)  # a client that lists no roots
                self.assertEqual(plain.call("huddle_info", meta=meta)["project"], "other")
                # Roots count only from the client's own answer, never from a tool call.
                spoofed = {**meta, "roots": [{"uri": self.workspace.as_uri()}]}
                self.assertEqual(plain.call("huddle_info", meta=spoofed)["project"], "other")
                self.assertIn("unexpected argument", plain.call("huddle_info", {"roots": [str(self.workspace)]})[1])
        self.assert_nothing_private_was_printed()

    def test_a_change_of_roots_moves_the_chat_within_its_project_and_is_refused_as_a_switch_across(self):
        second, decoy = self.folder("second"), self.folder("decoy", project="other")
        meta = {"threadId": THREAD_A}
        codex = self.start("codex", cwd=decoy, roots=[self.workspace])
        joined = codex.call("huddle_join", meta=meta)
        self.assertEqual((joined["identity"], joined["workspace_source"]), ("codex-build", "roots"))
        codex.roots = [second]
        codex.notify("notifications/roots/list_changed")
        info = codex.call("huddle_info", meta=meta)
        self.assertEqual((info["project"], info["workspace"], info["joined"]["identity"]),
                         ("demo", str(second), "codex-build"))
        self.assertEqual(codex.asked, 2)
        codex.roots = [decoy]
        codex.notify("notifications/roots/list_changed")
        info = codex.call("huddle_info", meta=meta)
        self.assertIn("stays with its first project, demo", info["problem"])
        self.assertIsNone(info["project"])
        self.assertIn("stays with its first project", codex.call("huddle_join", meta=meta)[1])
        self.assertEqual(self.seats(), {"codex-build": derived(MACHINE, "codex", THREAD_A)})
        self.assert_nothing_private_was_printed()

    def test_a_held_seat_is_refused_and_taken_at_once_after_its_holder_is_killed(self):
        holder, other = self.start("codex"), self.start("codex")
        self.assertEqual(holder.call("huddle_join", meta={"threadId": THREAD_A})["identity"], "codex-build")
        refused = other.call("huddle_join", meta={"threadId": THREAD_C})
        self.assertEqual(refused[0], "error")
        self.assertIn("held by a running chat", refused[1])
        self.assertEqual(self.seats(), {"codex-build": derived(MACHINE, "codex", THREAD_A)})
        holder.child.kill()  # SIGKILL on POSIX: no cleanup runs, so only the OS frees the lease
        holder.child.wait(timeout=5)
        started = time.monotonic()
        taken = other.call("huddle_join", meta={"threadId": THREAD_C})
        from agent_huddle.adapter import _TAKEOVER  # Windows frees a killed holder's lock only after a while
        self.assertLess(time.monotonic() - started, 2 + _TAKEOVER)
        self.assertEqual((taken["status"], taken["identity"]), ("joined", "codex-build"))
        self.assertEqual(self.seats(), {"codex-build": derived(MACHINE, "codex", THREAD_C)})
        self.assert_nothing_private_was_printed()

    def test_send_inbox_read_and_ack_between_two_adapters(self):
        codex, claude = self.start("codex"), self.start("claude-code", CLAUDE_CODE_SESSION_ID=CLAUDE_CHAT)
        self.assertEqual(codex.call("huddle_join", meta={"threadId": THREAD_A})["identity"], "codex-build")
        joined = claude.call("huddle_join")
        self.assertEqual((joined["identity"], joined["identity_source"]), ("claude-code-build", "claude_session_env"))
        sent = codex.call("huddle_send", {"recipient_role": "claude-code", "message_id": "e2e-1",
                                          "body": "please check line two\nand reply"}, {"threadId": THREAD_A})
        self.assertEqual((sent["recipient"], sent["state"], sent["recipient_seat"]),
                         ("claude-code-build", "queued", "held"))
        woken = claude.call("huddle_wait", {"seconds": 5})
        self.assertEqual([m["message_id"] for m in woken["messages"]], ["e2e-1"])
        self.assertEqual([m["message_id"] for m in claude.call("huddle_inbox")["messages"]], ["e2e-1"])
        line = claude.call("huddle_read", {"message_id": "e2e-1"})
        self.assertEqual(len(line.splitlines()), 1)
        self.assertEqual(json.loads(line)["body"], "please check line two\nand reply")
        for state in ("received", "running"):
            self.assertEqual(claude.call("huddle_ack", {"message_id": "e2e-1", "state": state})["state"], state)
        reply = claude.call("huddle_send", {"recipient_role": "codex", "message_id": "e2e-2", "body": "done",
                                            "reply_to": "e2e-1", "complete": True})
        self.assertEqual(reply["recipient"], "codex-build")
        self.assertEqual(claude.call("huddle_inbox")["messages"], [])
        self.assertEqual([m["message_id"] for m in codex.call("huddle_inbox", meta={"threadId": THREAD_A})["messages"]],
                         ["e2e-2"])
        self.assertEqual(json.loads(codex.call("huddle_read", {"message_id": "e2e-2"}, {"threadId": THREAD_A}))["body"],
                         "done")
        self.assertEqual(codex.call("huddle_ack", {"message_id": "e2e-2", "state": "received"},
                                    {"threadId": THREAD_A})["state"], "received")
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db:
            self.assertEqual(dict(db.execute("SELECT message_id, state FROM messages")),
                             {"e2e-1": "completed", "e2e-2": "received"})
        self.assert_nothing_private_was_printed()


@unittest.skipIf(os.name == "nt", "SIGTERM and SIGINT are POSIX; a Windows host closes stdin and ends the process")
class SignalTests(unittest.TestCase):
    def test_sigterm_ends_the_adapter_cleanly_and_frees_its_seat(self):
        self.check(signal.SIGTERM, 1.5)

    def test_sigint_frees_the_seat_and_ends_the_adapter_within_half_a_second(self):
        # Claude Code ends a stdio server with SIGINT and kills it 500 ms later; Python's default would raise
        # KeyboardInterrupt wherever the main thread happened to be.
        self.check(signal.SIGINT, 0.5)

    def check(self, signum, seconds):
        with tempfile.TemporaryDirectory() as temp:
            top = Path(temp).resolve()
            workspace, root, home = top / "repo", top / "mail", top / "home"
            workspace.mkdir()
            home.mkdir()
            create_configuration(root, "demo", ["codex", "cursor"])
            Mailbox(root, load_configuration(root)).close()
            bind(workspace, root, "demo", "build", {})
            with subprocess.Popen([sys.executable, "-B", "-m", "agent_huddle", "mcp", "--host", "codex"], cwd=workspace,
                                  env=private_env(home), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True) as child:
                guard = threading.Timer(10, child.kill)
                guard.start()
                try:
                    for mid, method, params in (
                            (1, "initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                                               "clientInfo": {"name": "t", "version": "0"}}),
                            (2, "tools/call", {"name": "huddle_join", "arguments": {},
                                               "_meta": {"threadId": "thread-a"}})):
                        child.stdin.write(json.dumps({"jsonrpc": "2.0", "id": mid, "method": method,
                                                      "params": params}) + "\n")
                        child.stdin.flush()
                        reply = json.loads(child.stdout.readline())
                    self.assertIs(reply["result"]["isError"], False, reply)
                    path = lease_path(root, "demo", "codex-build")
                    self.assertIsNone(Lease.try_acquire(path))
                    started = time.monotonic()
                    child.send_signal(signum)
                    self.assertEqual(child.wait(timeout=5), 0)
                    self.assertLess(time.monotonic() - started, seconds)
                    self.assertEqual(child.stderr.read(), "")
                finally:
                    guard.cancel()
            lease = Lease.try_acquire(path)
            self.assertIsNotNone(lease)
            lease.close()


if __name__ == "__main__":
    unittest.main()
