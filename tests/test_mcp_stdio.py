"""The stdlib MCP stdio framing: raw JSON lines in process, and the official SDK client when the extra is present."""
import asyncio
import io
import json
import os
from pathlib import Path
import sys
import unittest

from agent_huddle import __version__
from agent_huddle.mcp_stdio import Tool, ToolError, serve

SRC = Path(__file__).resolve().parents[1] / "src"
try:
    from mcp import Client, StdioServerParameters
    HAS_SDK = True
except ImportError:
    HAS_SDK = False

# A server process for the subprocess and SDK tests: the caller's tool table, then a line on stderr once serve returns.
DRIVER = """
import sys
from agent_huddle.mcp_stdio import Tool, ToolError, serve

def echo(arguments, meta):
    return {"arguments": arguments}

def fail(arguments, meta):
    raise ToolError("message unavailable")

serve([Tool("echo", "Return the arguments.", {"type": "object"}, echo, {"readOnlyHint": True}),
       Tool("fail", "Always fails.", {"type": "object"}, fail)],
      instructions="Test server.")
sys.stderr.write("served\\n")
sys.stderr.flush()
"""


def echo(arguments, meta):
    return {"arguments": arguments, "meta": meta}


def refuse(arguments, meta):
    raise ToolError("seat held by another chat")


def crash(arguments, meta):
    raise RuntimeError("secret-key-material")


TOOLS = [Tool("echo", "Return the arguments and the request _meta.", {"type": "object"}, echo, {"readOnlyHint": True}),
         Tool("listing", "Return a list.", {"type": "object", "additionalProperties": False}, lambda arguments, meta: [1, 2]),
         Tool("refuse", "Fail as a tool does.", {"type": "object"}, refuse),
         Tool("crash", "Fail as a bug does.", {"type": "object"}, crash),
         Tool("opaque", "Return a value JSON cannot hold.", {"type": "object"}, lambda arguments, meta: {"x": object()})]


def initialize(version, mid=1):
    return {"jsonrpc": "2.0", "id": mid, "method": "initialize",
            "params": {"protocolVersion": version, "capabilities": {}, "clientInfo": {"name": "test", "version": "0"}}}


def request(mid, method, params=None):
    message = {"jsonrpc": "2.0", "id": mid, "method": method}
    if params is not None:
        message["params"] = params
    return message


def exchange(*messages, tools=TOOLS, instructions=None):
    """Feed each message as one line (bytes go as they are), until EOF; return the response objects in output order."""
    lines = [m if isinstance(m, bytes) else json.dumps(m).encode() + b"\n" for m in messages]
    out = io.BytesIO()
    serve(tools, stdin=io.BytesIO(b"".join(lines)), stdout=out, instructions=instructions)
    return [json.loads(line) for line in out.getvalue().splitlines()]


def by_id(responses):
    return {r["id"]: r for r in responses}


class LegacyHandshakeTests(unittest.TestCase):
    def test_initialize_answers_each_supported_legacy_version_with_that_version(self):
        for version in ("2025-06-18", "2025-11-25"):
            with self.subTest(version=version):
                [reply] = exchange(initialize(version))
                self.assertEqual(reply["jsonrpc"], "2.0")
                self.assertEqual(reply["id"], 1)
                result = reply["result"]
                self.assertEqual(result["protocolVersion"], version)
                self.assertEqual(result["capabilities"], {"tools": {"listChanged": False}})
                self.assertEqual(result["serverInfo"], {"name": "agent-huddle", "version": __version__})
                self.assertNotIn("instructions", result)

    def test_initialize_counter_offers_the_newest_legacy_version_for_any_other(self):
        for version in ("2024-11-05", "2025-03-26", "2026-07-28", "1900-01-01"):
            with self.subTest(version=version):
                [reply] = exchange(initialize(version))
                self.assertEqual(reply["result"]["protocolVersion"], "2025-11-25")

    def test_instructions_are_returned_when_the_caller_gives_them(self):
        [reply] = exchange(initialize("2025-11-25"), instructions="Call huddle_info first.")
        self.assertEqual(reply["result"]["instructions"], "Call huddle_info first.")

    def test_notifications_get_no_response_of_any_kind(self):
        replies = exchange(initialize("2025-11-25"),
                           {"jsonrpc": "2.0", "method": "notifications/initialized"},
                           {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 99}},
                           {"jsonrpc": "2.0", "method": "notifications/not-a-real-one", "params": {}},
                           {"jsonrpc": "2.0", "method": "tools/list"},  # no id: a notification, even for a request method
                           request(2, "ping"))
        self.assertEqual([r["id"] for r in replies], [1, 2])
        self.assertEqual(replies[1]["result"], {})

    def test_tools_list_returns_the_caller_table_in_order(self):
        replies = by_id(exchange(initialize("2025-06-18"), request(2, "tools/list"), tools=TOOLS[:2]))
        self.assertEqual(replies[2]["result"], {"tools": [
            {"name": "echo", "description": "Return the arguments and the request _meta.", "inputSchema": {"type": "object"},
             "annotations": {"readOnlyHint": True}},
            {"name": "listing", "description": "Return a list.",
             "inputSchema": {"type": "object", "additionalProperties": False}}]})

    def test_tools_call_hands_the_arguments_and_the_request_meta_to_the_handler(self):
        call = request(2, "tools/call", {"name": "echo", "arguments": {"channel": "work"}, "_meta": {"threadId": "t-1"}})
        result = by_id(exchange(initialize("2025-11-25"), call))[2]["result"]
        value = {"arguments": {"channel": "work"}, "meta": {"threadId": "t-1"}}
        self.assertEqual(result, {"content": [{"type": "text", "text": json.dumps(value)}], "structuredContent": value,
                                  "isError": False})

    def test_tools_call_without_arguments_or_meta_hands_empty_objects(self):
        result = by_id(exchange(initialize("2025-11-25"), request(2, "tools/call", {"name": "echo"})))[2]["result"]
        self.assertEqual(result["structuredContent"], {"arguments": {}, "meta": {}})

    def test_a_result_that_is_not_an_object_is_text_only(self):
        result = by_id(exchange(initialize("2025-11-25"), request(2, "tools/call", {"name": "listing"})))[2]["result"]
        self.assertEqual(result, {"content": [{"type": "text", "text": "[1, 2]"}], "isError": False})


class ToolFailureTests(unittest.TestCase):
    """A failing tool is a result the model can read, never a protocol error and never the end of the loop."""

    def call(self, name):
        replies = by_id(exchange(initialize("2025-11-25"), request(2, "tools/call", {"name": name}), request(3, "ping")))
        self.assertEqual(replies[3]["result"], {})  # the loop carried on
        self.assertNotIn("error", replies[2])
        return replies[2]["result"]

    def test_a_tool_error_comes_back_as_an_is_error_result_with_its_message(self):
        self.assertEqual(self.call("refuse"), {"content": [{"type": "text", "text": "seat held by another chat"}],
                                               "isError": True})

    def test_an_unexpected_exception_is_an_is_error_result_that_hides_its_message(self):
        result = self.call("crash")
        self.assertIs(result["isError"], True)
        self.assertEqual(result["content"], [{"type": "text", "text": "crash failed (RuntimeError)"}])
        self.assertNotIn("secret-key-material", json.dumps(result))

    def test_a_value_json_cannot_hold_is_an_is_error_result(self):
        result = self.call("opaque")
        self.assertIs(result["isError"], True)
        self.assertEqual(result["content"], [{"type": "text", "text": "opaque failed (TypeError)"}])


@unittest.skipUnless(HAS_SDK, "install the optional [mcp] SDK extra for the conformance tests")
class SdkConformanceTests(unittest.TestCase):
    """The official SDK client against this stdlib server, as hosts run it: a child process on stdio."""

    def connect(self, mode):
        params = StdioServerParameters(command=sys.executable, args=["-B", "-c", DRIVER],
                                       env={"PYTHONPATH": str(SRC), "PYTHONDONTWRITEBYTECODE": "1"})
        return Client(params, mode=mode)

    def test_legacy_mode_negotiates_2025_11_25_and_calls_a_tool(self):
        async def check():
            async with self.connect("legacy") as client:
                self.assertEqual(client.protocol_version, "2025-11-25")
                self.assertEqual(client.server_info.name, "agent-huddle")
                self.assertEqual([t.name for t in (await client.list_tools()).tools], ["echo", "fail"])
                called = await client.call_tool("echo", {"channel": "work"})
                self.assertFalse(called.is_error)
                self.assertEqual(called.structured_content, {"arguments": {"channel": "work"}})
                failed = await client.call_tool("fail", {})
                self.assertTrue(failed.is_error)
                self.assertEqual(failed.content[0].text, "message unavailable")
        asyncio.run(check())


if __name__ == "__main__":
    unittest.main()
