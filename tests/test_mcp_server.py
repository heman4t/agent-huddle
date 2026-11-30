"""Transport-level tests using the real optional MCP SDK and an isolated local store."""
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

SRC = Path(__file__).resolve().parents[1] / "src"
try:
    from mcp.server.mcpserver import MCPServer
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from mcp.client.streamable_http import streamable_http_client
    import httpx2
    HAS_SDK = True
except ImportError:
    HAS_SDK = False


@unittest.skipUnless(HAS_SDK, "install the optional [mcp] SDK extra for protocol integration tests")
class TransportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        ws = Path(self.temp.name).resolve()
        self.root = ws / "mail"
        from agent_huddle.cli import create_configuration, load_configuration, Mailbox
        from agent_huddle.discovery import bind
        create_configuration(self.root, "proj", ["author", "reviewer"])
        Mailbox(self.root, load_configuration(self.root)).close()
        bind(ws, self.root, "proj", "work", {"host": "reviewer"})
        self.settings = {"AGENT_HUDDLE_MCP_WORKSPACE":str(ws),"HUDDLE_AGENT":"host","HUDDLE_SESSION":"private-chat-id"}
        self.env = {**self.settings, "PYTHONPATH":str(SRC), "PYTHONDONTWRITEBYTECODE":"1"}

    def test_sdk_stdio_session_bound_tools(self):
        async def check():
            params=StdioServerParameters(command=sys.executable, args=["-B","-m","agent_huddle.mcp_server"], env=self.env)
            async with stdio_client(params) as (r,w), ClientSession(r,w) as client:
                await client.initialize()
                tools = (await client.list_tools()).tools
                self.assertEqual({t.name for t in tools}, {"huddle_info","huddle_doctor","huddle_join","huddle_inbox","huddle_read","huddle_ack","huddle_leave"})
                for t in tools:
                    for reserved in ("root","project","session","channel","agent","workspace"):
                        if (t.name, reserved) != ("huddle_join","channel"):
                            self.assertNotIn(reserved,t.input_schema.get("properties",{}))
                self.assertTrue((await client.call_tool("huddle_inbox",{})).is_error)
                with sqlite3.connect(self.root/"mailbox.sqlite3") as db:
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM seats").fetchone()[0],0)
                self.assertTrue((await client.call_tool("huddle_join",{"channel":"unapproved"})).is_error)
                joined=await client.call_tool("huddle_join",{})
                self.assertFalse(joined.is_error,joined)
                self.assertNotIn("private-chat-id",str(joined))
                self.assertIn("reviewer-work",str(joined))
                with sqlite3.connect(self.root/"mailbox.sqlite3") as db:
                    db.executemany("INSERT INTO messages VALUES(?,?,?,?,?,?,?,?,?,?)", [
                      ("proj","own","author-work","reviewer-work",None,"own body",0,9999999999,"queued",0),
                      ("proj","other","reviewer-work","author-work",None,"private peer body",0,9999999999,"queued",0)])
                inbox=await client.call_tool("huddle_inbox",{})
                self.assertIn("own",str(inbox)); self.assertNotIn("own body",str(inbox))
                self.assertNotIn("private peer body",str(inbox))
                own=await client.call_tool("huddle_read",{"message_id":"own"})
                self.assertIn("own body",str(own))
                other=await client.call_tool("huddle_read",{"message_id":"other"})
                self.assertTrue(other.is_error,other); self.assertNotIn("private peer body",str(other))
                self.assertFalse((await client.call_tool("huddle_ack",{"message_id":"own","state":"received"})).is_error)
                with sqlite3.connect(self.root/"mailbox.sqlite3") as db:
                    db.execute("UPDATE seats SET session='replacement' WHERE identity='reviewer-work'")
                self.assertTrue((await client.call_tool("huddle_read",{"message_id":"own"})).is_error)
                self.assertTrue((await client.call_tool("huddle_leave",{})).is_error)
                with sqlite3.connect(self.root/"mailbox.sqlite3") as db:
                    self.assertEqual(db.execute("SELECT session FROM seats").fetchone(),("replacement",))
        asyncio.run(check())

    def test_http_requires_bearer_and_exposes_optional_send_over_sdk(self):
        from agent_huddle.mcp_server import build, http_app
        self.settings["AGENT_HUDDLE_MCP_ALLOW_SEND"]="1"
        self.settings["AGENT_HUDDLE_MCP_CHANNELS"]="ops,review"
        key="t"*48
        server=build(self.settings)
        with self.assertRaises(ValueError):
            http_app(server,"",8765)
        app=http_app(server,key,8765)
        async def check():
            async with app.router.lifespan_context(app):
                url="http://127.0.0.1:8765/mcp"
                async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app)) as http:
                    self.assertEqual((await http.post(url)).status_code,401)
                    http.headers["Authorization"]="Bearer "+key
                    self.assertEqual((await http.post(url,headers={"Origin":"https://unexpected.example"})).status_code,403)
                    async with streamable_http_client(url,http_client=http) as (r,w), ClientSession(r,w) as client:
                        await client.initialize()
                        self.assertIn("huddle_send",{t.name for t in (await client.list_tools()).tools})
                        info=await client.call_tool("huddle_info",{})
                        self.assertIn("ops",str(info))
                        self.assertFalse((await client.call_tool("huddle_join",{"channel":"ops"})).is_error)
                        self.assertFalse((await client.call_tool("huddle_leave",{})).is_error)
                        self.assertTrue((await client.call_tool("huddle_inbox",{})).is_error)
                        self.assertFalse((await client.call_tool("huddle_join",{})).is_error)
                        for _ in range(2):
                            sent=await client.call_tool("huddle_send",{"recipient_role":"author","message_id":"one","body":"hello"})
                            self.assertFalse(sent.is_error,sent)
                        with sqlite3.connect(self.root/"mailbox.sqlite3") as db:
                            self.assertEqual(db.execute("SELECT recipient,COUNT(*) FROM messages GROUP BY recipient").fetchall(),[("author-work",1)])
        asyncio.run(check())

    @staticmethod
    def call(server, name, args=None):
        return json.loads(asyncio.run(server.call_tool(name, args or {})).content[0].text)

    def test_join_without_channel_stays_inside_the_allowlist(self):
        from agent_huddle.cli import Mailbox, load_configuration
        from agent_huddle.discovery import bind
        from agent_huddle.mcp_server import build
        from mcp.server.mcpserver.exceptions import ToolError
        ws = Path(self.temp.name).resolve() / "solo"
        (ws / ".git").mkdir(parents=True)  # its own workspace, with no default channel
        bind(ws, self.root, "proj", None, {})
        box = Mailbox(self.root, load_configuration(self.root))
        for session, name in (("a1", "secret"), ("a2", "issue-9"), ("a3", "issue-10")):
            box.membership("proj", "author", name, session, leave=False)
        box.membership("proj", "reviewer", "payroll", "held-chat", leave=False)
        settings = {"AGENT_HUDDLE_MCP_WORKSPACE": str(ws), "HUDDLE_AGENT": "reviewer",
                    "AGENT_HUDDLE_MCP_CHANNELS": "issue-9,issue-10"}
        with self.assertRaisesRegex(ToolError, "already holds"):
            self.call(build({**settings, "HUDDLE_SESSION": "held-chat"}), "huddle_join")
        server = build({**settings, "HUDDLE_SESSION": "new-chat"})
        with self.assertRaisesRegex(ToolError, "issue-10.*issue-9") as failure:
            self.call(server, "huddle_join")
        self.assertNotIn("secret", str(failure.exception))
        box.membership("proj", "author", "issue-10", "a3", leave=True)
        box.close()
        joined = self.call(server, "huddle_join")
        self.assertEqual((joined["identity"], joined["selection"]), ("reviewer-issue-9", "waiting"))
        with sqlite3.connect(self.root/"mailbox.sqlite3") as db:
            self.assertEqual(sorted(db.execute("SELECT identity,session FROM seats WHERE identity LIKE 'reviewer-%'")),
                             [("reviewer-issue-9", "new-chat"), ("reviewer-payroll", "held-chat")])

    def test_mcp_writes_retire_finished_bodies_after_retention(self):
        from agent_huddle.mcp_server import build
        send = {**self.settings, "AGENT_HUDDLE_MCP_ALLOW_SEND": "1"}
        author = build({**send, "HUDDLE_AGENT": "author", "HUDDLE_SESSION": "author-chat"})
        reviewer = build(send)
        for server in (author, reviewer):
            self.call(server, "huddle_join")
        body = "retire-me " * 2000  # spans overflow pages, which must be scrubbed too
        self.call(author, "huddle_send", {"recipient_role": "reviewer", "message_id": "m1", "body": body})
        for state in ("received", "running", "completed"):
            self.call(reviewer, "huddle_ack", {"message_id": "m1", "state": state})
        database = self.root/"mailbox.sqlite3"
        with sqlite3.connect(database) as db:  # 25 hours pass
            db.execute("UPDATE messages SET updated_at=updated_at-90000")
        self.call(author, "huddle_send", {"recipient_role": "reviewer", "message_id": "m2", "body": "next"})
        with sqlite3.connect(database) as db:
            self.assertEqual(db.execute("SELECT body FROM messages WHERE message_id='m1'").fetchone(), ("",))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM acknowledgments WHERE message_id='m1'").fetchone(), (0,))
        self.assertNotIn(b"retire-me", database.read_bytes())

    def test_mcp_retention_stays_in_the_bound_project_while_the_cli_retires_all(self):
        from agent_huddle.mcp_server import build
        (self.root / "config.json").write_text(json.dumps(
            {"version": 1, "projects": {"proj": ["author", "reviewer"], "other": ["x", "y"]}}))
        server = build(self.settings)
        self.call(server, "huddle_join")
        database = self.root/"mailbox.sqlite3"
        with sqlite3.connect(database) as db:  # both finished more than 24 hours ago
            db.executemany("INSERT INTO messages VALUES(?,?,?,?,?,?,?,?,?,?)", [
                ("proj", "a-old", "author-work", "reviewer-work", None, "a body", 0, 1, "completed", 0),
                ("other", "b-old", "x", "y", None, "b body", 0, 1, "completed", 0),
                ("proj", "own", "author-work", "reviewer-work", None, "own body", 0, 9999999999, "queued", 0)])
        self.call(server, "huddle_ack", {"message_id": "own", "state": "received"})
        bodies = "SELECT message_id, body FROM messages WHERE message_id LIKE '%-old' ORDER BY message_id"
        with sqlite3.connect(database) as db:
            self.assertEqual(db.execute(bodies).fetchall(), [("a-old", ""), ("b-old", "b body")])
        run = subprocess.run([sys.executable, "-B", "-m", "agent_huddle", "--root", str(self.root), "init"],
                             env=self.env, capture_output=True, text=True, timeout=10)
        self.assertEqual(run.returncode, 0, run.stderr)
        with sqlite3.connect(database) as db:
            self.assertEqual(db.execute(bodies).fetchall(), [("a-old", ""), ("b-old", "")])

    def test_send_without_ttl_gets_the_store_default_and_explicit_bounds_hold(self):
        from agent_huddle.mcp_server import build
        from mcp.server.mcpserver.exceptions import ToolError
        server = build({**self.settings, "AGENT_HUDDLE_MCP_ALLOW_SEND": "1"})
        self.call(server, "huddle_join")
        send = {"recipient_role": "author", "body": "hello"}
        self.call(server, "huddle_send", {**send, "message_id": "default"})
        self.call(server, "huddle_send", {**send, "message_id": "short", "ttl": 60})
        for ttl in (0, 86401):
            with self.assertRaisesRegex(ToolError, "ttl must be greater than zero and at most 86400"):
                self.call(server, "huddle_send", {**send, "message_id": f"bad-{ttl}", "ttl": ttl})
        with sqlite3.connect(self.root/"mailbox.sqlite3") as db:
            lifetimes = dict(db.execute("SELECT message_id, expires_at - created_at FROM messages"))
        self.assertEqual(set(lifetimes), {"default", "short"})
        self.assertAlmostEqual(lifetimes["default"], 86400, places=3)
        self.assertAlmostEqual(lifetimes["short"], 60, places=3)

    def test_leave_survives_a_roster_edit_colliding_with_the_held_seat(self):
        from agent_huddle.mcp_server import build
        server = build(self.settings)
        self.call(server, "huddle_join")
        (self.root / "config.json").write_text(json.dumps(  # a new base named like the held seat
            {"version": 1, "projects": {"proj": ["author", "reviewer", "reviewer-work"]}}))
        self.assertEqual(self.call(server, "huddle_leave"), {"identity": "reviewer-work", "left": True})
        with sqlite3.connect(self.root/"mailbox.sqlite3") as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM seats").fetchone(), (0,))

    def test_incompatible_store_layout_is_refused_by_read_and_write_tools(self):
        from agent_huddle.mcp_server import build
        from mcp.server.mcpserver.exceptions import ToolError
        server = build(self.settings)
        self.call(server, "huddle_join")
        with sqlite3.connect(self.root/"mailbox.sqlite3") as db:
            db.execute("INSERT INTO messages VALUES(?,?,?,?,?,?,?,?,?,?)",
                       ("proj", "own", "author-work", "reviewer-work", None, "own body", 0, 9999999999, "queued", 0))
            db.execute("ALTER TABLE messages ADD COLUMN priority INTEGER DEFAULT 0")
        for name, args in (("huddle_inbox", {}), ("huddle_ack", {"message_id": "own", "state": "received"})):
            with self.assertRaisesRegex(ToolError, f"{name}: incompatible mailbox schema"):
                self.call(server, name, args)
        with sqlite3.connect(self.root/"mailbox.sqlite3") as db:
            self.assertEqual(db.execute("SELECT state FROM messages").fetchall(), [("queued",)])

    def test_inbox_skips_a_retired_unclaimed_tombstone_but_lists_fresh_mail(self):
        from agent_huddle.mcp_server import build
        server = build(self.settings)
        self.call(server, "huddle_join")
        with sqlite3.connect(self.root/"mailbox.sqlite3") as db:  # retention leaves an empty body behind
            db.executemany("INSERT INTO messages VALUES(?,?,?,?,?,?,?,?,?,?)", [
                ("proj", "stale", "author-work", "reviewer-work", None, "", 0, 1, "queued", 0),
                ("proj", "fresh", "author-work", "reviewer-work", None, "new body", 1, 9999999999, "queued", 1)])
        inbox = self.call(server, "huddle_inbox")
        self.assertEqual(([m["message_id"] for m in inbox["messages"]], inbox["has_more"]), (["fresh"], False))

    def test_errors_do_not_reveal_message_ids_of_other_seats(self):
        import argparse
        from agent_huddle.cli import Mailbox, load_configuration
        from agent_huddle.mcp_server import build
        from mcp.server.mcpserver.exceptions import ToolError
        box = Mailbox(self.root, load_configuration(self.root))
        box.membership("proj", "author", "secret", "author-chat", leave=False)
        box.send(argparse.Namespace(project="proj", sender="author-secret", recipient="reviewer-secret", id="elsewhere",
                                    body="secret body", reply_to=None, ttl=3600, session="author-chat"))
        box.close()
        server = build({**self.settings, "AGENT_HUDDLE_MCP_ALLOW_SEND": "1"})
        self.call(server, "huddle_join")
        for name, args in (("huddle_read", lambda mid: {"message_id": mid}),
                           ("huddle_ack", lambda mid: {"message_id": mid, "state": "received"}),
                           ("huddle_send", lambda mid: {"recipient_role": "author", "message_id": "re-" + mid,
                                                        "body": "hi", "reply_to": mid})):
            answers = []
            for mid in ("elsewhere", "missing"):
                with self.assertRaises(ToolError) as failure:
                    self.call(server, name, args(mid))
                answers.append(str(failure.exception))
            self.assertEqual(answers, [f"Error executing tool {name}: message unavailable"] * 2)


class ExampleConfigTests(unittest.TestCase):
    def test_example_session_placeholder_cannot_start_a_server(self):
        from agent_huddle.cli import create_configuration, load_configuration, Mailbox
        from agent_huddle.discovery import bind
        from agent_huddle.mcp_server import binding
        example = json.loads((SRC.parent / "examples" / "provider-mcp.json").read_text(encoding="utf-8"))
        placeholder = example["mcpServers"]["agent-huddle"]["env"]["HUDDLE_SESSION"]
        with tempfile.TemporaryDirectory() as temp:
            ws = Path(temp).resolve()
            create_configuration(ws / "mail", "proj", ["author", "reviewer"])
            Mailbox(ws / "mail", load_configuration(ws / "mail")).close()
            bind(ws, ws / "mail", "proj", "work", {})
            env = {"AGENT_HUDDLE_MCP_WORKSPACE": str(ws), "HUDDLE_AGENT": "reviewer"}
            binding({**env, "HUDDLE_SESSION": "real-chat-id"})  # everything else in the setup is valid
            with self.assertRaisesRegex(ValueError, "stable session ID"):
                binding({**env, "HUDDLE_SESSION": placeholder})
