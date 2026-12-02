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

import agent_huddle
from agent_huddle.cli import Mailbox, create_configuration, json_line, load_configuration
from agent_huddle.discovery import bind
from agent_huddle.leases import Lease, lease_path
from agent_huddle.team import team_join_registration

SOURCE = str(Path(agent_huddle.__file__).resolve().parents[1])
READ_ONLY = ("huddle_info", "huddle_inbox", "huddle_read", "huddle_channels", "huddle_wait")
WRITING = ("huddle_send", "huddle_join", "huddle_ack", "huddle_leave")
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

    def message(self, message_id, sender, recipient, body="hello", state="queued"):
        now = time.time()
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db, db:
            db.execute("INSERT INTO messages VALUES(?,?,?,?,?,?,?,?,?,?)",
                       ("demo", message_id, sender, recipient, None, body, now, now + 600, state, now))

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
                         {"identity": "codex-build", "channel": "build"})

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


@unittest.skipIf(os.name == "nt", "SIGTERM is POSIX")
class SignalTests(unittest.TestCase):
    def test_sigterm_ends_the_adapter_cleanly_and_frees_its_seat(self):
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
                    child.send_signal(signal.SIGTERM)
                    self.assertEqual(child.wait(timeout=5), 0)
                    self.assertLess(time.monotonic() - started, 1.5)
                    self.assertEqual(child.stderr.read(), "")
                finally:
                    guard.cancel()
            lease = Lease.try_acquire(path)
            self.assertIsNotNone(lease)
            lease.close()


if __name__ == "__main__":
    unittest.main()
