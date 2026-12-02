"""The stdlib MCP stdio framing: raw JSON lines in process, and the official SDK client when the extra is present."""
import asyncio
import io
import json
import os
from pathlib import Path
import queue
import signal
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

from agent_huddle import __version__
from agent_huddle.mcp_stdio import Tool, ToolError, serve

SRC = Path(__file__).resolve().parents[1] / "src"
try:
    from mcp import Client, StdioServerParameters
    HAS_SDK = True
except ImportError:
    HAS_SDK = False

# A server process for the subprocess and SDK tests. Given the argument "report", it says on stderr that serve returned.
DRIVER = """
import sys, threading
from agent_huddle.mcp_stdio import Tool, ToolError, serve

def echo(arguments, meta):
    return {"arguments": arguments}

def fail(arguments, meta):
    raise ToolError("message unavailable")

def hang(arguments, meta):
    threading.Event().wait(30)
    return {}

def big(arguments, meta):
    return {"pad": "x" * (2 << 20)}

serve([Tool("echo", "Return the arguments.", {"type": "object"}, echo, {"readOnlyHint": True}),
       Tool("fail", "Always fails.", {"type": "object"}, fail),
       Tool("hang", "Wait thirty seconds.", {"type": "object"}, hang),
       Tool("big", "Return two mebibytes.", {"type": "object"}, big)],
      instructions="Test server.")
if sys.argv[1:] == ["report"]:  # as bytes: text-mode stderr would end the line with "\\r\\n" on Windows
    sys.stderr.flush()
    sys.stderr.buffer.write(b"served\\n")
    sys.stderr.buffer.flush()
"""


def echo(arguments, meta):
    return {"arguments": arguments, "meta": meta}


def refuse(arguments, meta):
    raise ToolError("seat held by another chat")


def crash(arguments, meta):
    raise RuntimeError("secret-key-material")


def leave(arguments, meta):
    sys.exit(2)


TOOLS = [Tool("echo", "Return the arguments and the request _meta.", {"type": "object"}, echo, {"readOnlyHint": True}),
         Tool("listing", "Return a list.", {"type": "object", "additionalProperties": False}, lambda arguments, meta: [1, 2]),
         Tool("refuse", "Fail as a tool does.", {"type": "object"}, refuse),
         Tool("crash", "Fail as a bug does.", {"type": "object"}, crash),
         Tool("exit", "Call sys.exit.", {"type": "object"}, leave),
         Tool("opaque", "Return a value JSON cannot hold.", {"type": "object"}, lambda arguments, meta: {"x": object()}),
         Tool("nan", "Return a number JSON has no word for.", {"type": "object"}, lambda arguments, meta: {"x": float("nan")})]


def strict(constant):
    """json.loads accepts NaN and Infinity; JSON, and the parsers hosts use, do not."""
    raise ValueError(f"{constant} on stdout is not JSON")


def initialize(version, mid=1):
    return {"jsonrpc": "2.0", "id": mid, "method": "initialize",
            "params": {"protocolVersion": version, "capabilities": {}, "clientInfo": {"name": "test", "version": "0"}}}


def request(mid, method, params=None):
    message = {"jsonrpc": "2.0", "id": mid, "method": method}
    if params is not None:
        message["params"] = params
    return message


MODERN_META = {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
               "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "0"},
               "io.modelcontextprotocol/clientCapabilities": {}}
SERVER_STAMP = {"io.modelcontextprotocol/serverInfo": {"name": "agent-huddle", "version": __version__}}
EVERY_VERSION = ["2026-07-28", "2025-11-25", "2025-06-18"]


def modern(mid, method, params=None, meta=MODERN_META):
    """A 2026-07-28 request: no handshake, the version and capabilities in its own _meta."""
    return request(mid, method, {**(params or {}), "_meta": dict(meta)})


def exchange(*messages, tools=TOOLS, instructions=None, out=None, roots=None):
    """Feed each message as one line (bytes go as they are), until EOF; return the response objects in output order.
    serve() runs on a thread, so a server that never returns fails the test instead of hanging the whole run."""
    lines = [m if isinstance(m, bytes) else json.dumps(m).encode() + b"\n" for m in messages]
    out, raised = io.BytesIO() if out is None else out, []

    def run():
        try:
            serve(tools, stdin=io.BytesIO(b"".join(lines)), stdout=out, instructions=instructions, roots=roots)
        except BaseException as error:
            raised.append(error)

    server = threading.Thread(target=run, name="exchange", daemon=True)
    server.start()
    server.join(5.0)
    if server.is_alive():
        raise AssertionError("serve() was still running 5 s after its stdin ended")
    if raised:
        raise raised[0]
    return [json.loads(line, parse_constant=strict) for line in out.getvalue().splitlines()]


def by_id(responses):
    return {r["id"]: r for r in responses}


class Stalled(io.BytesIO):
    """A stdout whose first write waits for `resume`, as a pipe does when the host has stopped reading it."""

    def __init__(self):
        super().__init__()
        self.resume, self.writes, self.writer = threading.Event(), 0, None

    def write(self, data):
        self.writes += 1
        if self.writes == 1:
            self.writer = threading.current_thread()
            self.resume.wait(5)
        return super().write(data)


def read_line(stream, timeout=5.0):
    """One line from a child's pipe; queue.Empty after `timeout` seconds instead of blocking the test run."""
    box = queue.Queue()
    threading.Thread(target=lambda: box.put(stream.readline()), daemon=True).start()
    return box.get(timeout=timeout)


class Closed(io.BytesIO):
    """A stdout the host has closed: every write fails, as one to a pipe with no reader does."""

    def write(self, data):
        raise BrokenPipeError("the host closed stdout")


def pings(count):
    """`count` pings of about 2 kB each, ids 0 to count - 1: a few hundred are more than the pipe, the server's read
    chunk, its line queue and its cap on waiting answers hold together."""
    return b"".join(json.dumps(request(i, "ping", {"pad": "x" * 2000})).encode() + b"\n" for i in range(count))


def feed(fd, data):
    """Write `data` to the pipe `fd` on a thread, as a host that keeps sending. Returns the thread and an event set once
    all of it is in the pipe; a pipe the server closed ends the thread without setting it."""
    done = threading.Event()

    def run():
        view = memoryview(data)
        try:
            while view:
                view = view[os.write(fd, view):]
        except OSError:
            return
        done.set()

    thread = threading.Thread(target=run, name="feed", daemon=True)
    thread.start()
    return thread, done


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

    def test_tool_text_carries_non_ascii_characters_as_they_are(self):
        call = request(2, "tools/call", {"name": "echo", "arguments": {"body": "नमस्ते café"}})
        result = by_id(exchange(initialize("2025-11-25"), call))[2]["result"]
        self.assertEqual(result["content"][0]["text"], '{"arguments": {"body": "नमस्ते café"}, "meta": {}}')

    def test_a_result_that_is_not_an_object_is_text_only(self):
        result = by_id(exchange(initialize("2025-11-25"), request(2, "tools/call", {"name": "listing"})))[2]["result"]
        self.assertEqual(result, {"content": [{"type": "text", "text": "[1, 2]"}], "isError": False})

    def test_a_text_result_is_that_text_itself_with_no_structured_copy(self):
        # How a caller sends a line it escaped itself, such as a message body, without JSON-encoding it again.
        from agent_huddle.mcp_stdio import Text
        line = '{"body": "one\\u2028two \\"quoted\\""}'
        tools = [Tool("line", "Return one line of text.", {"type": "object"}, lambda arguments, meta: Text(line))]
        call = request(2, "tools/call", {"name": "line"})
        result = by_id(exchange(initialize("2025-11-25"), call, tools=tools))[2]["result"]
        self.assertEqual(result, {"content": [{"type": "text", "text": line}], "isError": False})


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

    def test_a_handler_that_calls_sys_exit_is_an_is_error_result(self):
        self.assertEqual(self.call("exit"), {"content": [{"type": "text", "text": "exit failed (SystemExit)"}],
                                             "isError": True})

    def test_a_value_json_cannot_hold_is_an_is_error_result(self):
        result = self.call("opaque")
        self.assertIs(result["isError"], True)
        self.assertEqual(result["content"], [{"type": "text", "text": "opaque failed (TypeError)"}])

    def test_a_number_json_has_no_word_for_is_an_is_error_result_not_invalid_json(self):
        result = self.call("nan")  # exchange() parses stdout strictly, so a bare NaN there fails the test
        self.assertIs(result["isError"], True)
        self.assertEqual(result["content"], [{"type": "text", "text": "nan failed (ValueError)"}])


class ProtocolErrorTests(unittest.TestCase):
    """Bad input gets the JSON-RPC error the spec names, and the line after it is still served."""

    def answer(self, *lines):
        """The replies to `lines` sent after a legacy handshake, checking that a final ping is still answered. Errors
        come in line order; a tool call's result may come later, since calls run beside the reader."""
        replies = exchange(initialize("2025-11-25", mid="init"), *lines, request("last", "ping"))
        self.assertEqual(replies[0]["id"], "init")
        self.assertEqual([r for r in replies if r["id"] == "last"], [{"jsonrpc": "2.0", "id": "last", "result": {}}])
        return [r for r in replies[1:] if r["id"] != "last"]

    def assert_errors(self, replies, expected):
        self.assertEqual([(r["id"], r["error"]["code"]) for r in replies], expected)
        for reply in replies:
            self.assertEqual(reply["jsonrpc"], "2.0")
            self.assertNotIn("result", reply)
            self.assertIsInstance(reply["error"]["message"], str)

    def test_malformed_json_is_a_parse_error_with_a_null_id(self):
        replies = self.answer(b'{"jsonrpc": "2.0", "id": 5,\n', b"\xff\xfe\n", b"[" * 100000 + b"\n")
        self.assert_errors(replies, [(None, -32700)] * 3)

    def test_a_line_that_is_not_one_request_object_is_an_invalid_request(self):
        batch = [request(6, "ping"), request(7, "ping")]  # batching left JSON-RPC over MCP in 2025-06-18
        replies = self.answer(json.dumps(batch).encode() + b"\n", b"[]\n", b"3\n", b'"ping"\n', b"null\n")
        self.assert_errors(replies, [(None, -32600)] * 5)

    def test_a_bad_envelope_is_an_invalid_request_answered_to_its_id(self):
        replies = self.answer({"id": 7, "method": "ping"}, {"jsonrpc": "1.0", "id": 8, "method": "ping"},
                              {"jsonrpc": "2.0", "id": 9}, {"jsonrpc": "2.0", "id": 10, "method": 5},
                              {"method": "notifications/initialized"})
        self.assert_errors(replies, [(7, -32600), (8, -32600), (9, -32600), (10, -32600), (None, -32600)])

    def test_a_response_to_no_request_of_the_server_is_never_answered(self):
        # Answering a response could start an endless exchange with a client that answers errors in turn.
        self.assertEqual(self.answer({"jsonrpc": "2.0", "id": 11, "result": {}}, {"id": 12, "result": {}},
                                     {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "x"}},
                                     {"jsonrpc": "2.0", "id": [1], "result": {}}), [])

    def test_an_id_that_is_not_a_string_or_an_integer_is_an_invalid_request_with_a_null_id(self):
        replies = self.answer(*({"jsonrpc": "2.0", "id": mid, "method": "ping"} for mid in (None, 1.5, True, [1], {})))
        self.assert_errors(replies, [(None, -32600)] * 5)

    def test_a_line_over_one_mebibyte_is_refused_unread_and_one_at_the_limit_is_served(self):
        limit = 1 << 20

        def call(mid, size):
            base = json.dumps(request(mid, "tools/call", {"name": "echo", "arguments": {"pad": ""}}))
            return json.dumps(request(mid, "tools/call", {"name": "echo", "arguments": {"pad": "x" * (size - len(base))}}))

        at, over = call("at", limit).encode(), call("over", limit + 1).encode()
        self.assertEqual((len(at), len(over)), (limit, limit + 1))
        replies = self.answer(at + b"\n", over + b"\n", b"x" * (3 * limit) + b"\n")
        [served] = [r for r in replies if r["id"] == "at"]
        self.assertEqual(len(served["result"]["structuredContent"]["arguments"]["pad"]), limit - len(call("at", 0)))
        self.assert_errors([r for r in replies if r["id"] != "at"], [(None, -32600)] * 2)

    def test_an_over_long_last_line_without_a_newline_is_refused(self):
        replies = exchange(initialize("2025-11-25"), b"{" * ((1 << 20) + 1))
        self.assert_errors(replies[1:], [(None, -32600)])

    def test_an_unknown_method_is_method_not_found(self):
        replies = self.answer(request(4, "resources/list"), request(5, "notifications/initialized"), request(6, "prompts/get"))
        self.assert_errors(replies, [(4, -32601), (5, -32601), (6, -32601)])

    def test_invalid_params_are_refused_with_invalid_params(self):
        replies = self.answer(request(2, "tools/call", {"name": "nope"}), request(3, "tools/call", {}),
                              request(4, "tools/call", {"name": 5}), request(5, "tools/call", {"name": "echo", "arguments": "x"}),
                              request(6, "tools/call", {"name": "echo", "arguments": [1]}),
                              {"jsonrpc": "2.0", "id": 7, "method": "tools/list", "params": [1]},
                              request(8, "tools/call", {"name": "echo", "_meta": "x"}),
                              request(9, "initialize", {}), request(10, "initialize", {"protocolVersion": 20250618}))
        self.assert_errors(replies, [(n, -32602) for n in range(2, 11)])
        self.assertEqual(replies[0]["error"]["message"], "Unknown tool: nope")

    def test_null_arguments_are_no_arguments(self):
        [reply] = self.answer(request(2, "tools/call", {"name": "echo", "arguments": None}))
        self.assertEqual(reply["result"]["structuredContent"], {"arguments": {}, "meta": {}})

    def test_a_tool_request_before_initialize_is_invalid_params_and_runs_nothing(self):
        replies = exchange(request(1, "tools/list"), request(2, "tools/call", {"name": "crash"}), request(3, "ping"))
        self.assert_errors(replies[:2], [(1, -32602), (2, -32602)])
        self.assertEqual(replies[2]["result"], {})

    def test_blank_lines_are_skipped(self):
        self.assertEqual(self.answer(b"\n", b"   \r\n", b"\t\n"), [])


class ModernEraTests(unittest.TestCase):
    """2026-07-28: no handshake; each request names its version, and the same process still serves legacy clients."""

    def test_server_discover_lists_every_version_and_marks_the_result_uncacheable(self):
        [reply] = exchange(modern(1, "server/discover"), instructions="Call huddle_info first.")
        self.assertEqual(reply["result"], {
            "resultType": "complete", "supportedVersions": EVERY_VERSION, "capabilities": {"tools": {"listChanged": False}},
            "instructions": "Call huddle_info first.", "ttlMs": 0, "cacheScope": "private", "_meta": SERVER_STAMP})

    def test_a_modern_tools_list_needs_no_initialize_and_carries_the_cache_hints(self):
        [reply] = exchange(modern(1, "tools/list"), tools=TOOLS[:1])
        self.assertEqual(reply["result"], {"resultType": "complete", "tools": [TOOLS[0].listing()], "ttlMs": 0,
                                           "cacheScope": "private", "_meta": SERVER_STAMP})

    def test_a_modern_tools_call_is_complete_and_its_handler_sees_the_request_meta(self):
        meta = {**MODERN_META, "threadId": "t-2"}
        replies = by_id(exchange(modern(1, "tools/call", {"name": "echo", "arguments": {"a": 1}}, meta=meta),
                                 modern(2, "tools/call", {"name": "refuse"})))
        called = replies[1]["result"]
        self.assertEqual((called["resultType"], called["isError"], called["_meta"]), ("complete", False, SERVER_STAMP))
        self.assertEqual(called["structuredContent"], {"arguments": {"a": 1}, "meta": meta})
        self.assertNotIn("ttlMs", called)
        refused = replies[2]["result"]
        self.assertEqual((refused["resultType"], refused["isError"]), ("complete", True))

    def test_an_unsupported_version_is_minus_32022_naming_the_supported_ones(self):
        for method in ("server/discover", "tools/list", "tools/call", "no/such-method"):
            for version in ("1900-01-01", "2025-11-25"):  # a handshake-era version never travels in _meta
                with self.subTest(method=method, version=version):
                    meta = {**MODERN_META, "io.modelcontextprotocol/protocolVersion": version}
                    [reply] = exchange(modern(1, method, {"name": "echo"}, meta=meta))
                    self.assertEqual(reply["error"], {"code": -32022, "message": "Unsupported protocol version",
                                                      "data": {"supported": EVERY_VERSION, "requested": version}})

    def test_a_modern_request_without_its_required_meta_is_invalid_params(self):
        version = {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}
        metas = [version, {**version, "io.modelcontextprotocol/clientCapabilities": []},
                 {**MODERN_META, "io.modelcontextprotocol/protocolVersion": 20260728}]
        replies = exchange(*(modern(n, "tools/list", meta=meta) for n, meta in enumerate(metas)))
        self.assertEqual([(r["id"], r["error"]["code"]) for r in replies], [(0, -32602), (1, -32602), (2, -32602)])

    def test_server_discover_without_a_version_is_invalid_params_in_either_era(self):
        replies = exchange(request(1, "server/discover"), initialize("2025-11-25", mid=2), request(3, "server/discover"))
        self.assertEqual([(r["id"], r.get("error", {}).get("code")) for r in replies], [(1, -32602), (2, None), (3, -32602)])

    def test_ping_and_initialize_are_not_modern_methods(self):
        replies = exchange(modern(1, "ping"), modern(2, "initialize", initialize("2025-11-25")["params"]))
        self.assertEqual([(r["id"], r["error"]["code"]) for r in replies], [(1, -32601), (2, -32601)])

    def test_one_process_serves_both_eras_request_by_request(self):
        replies = by_id(exchange(initialize("2025-06-18"), request(2, "tools/list"), modern(3, "tools/list"),
                                 request(4, "tools/call", {"name": "echo"}), modern(5, "tools/call", {"name": "echo"}),
                                 tools=TOOLS[:1]))
        for legacy in (2, 4):
            self.assertFalse({"resultType", "ttlMs", "cacheScope", "_meta"} & set(replies[legacy]["result"]))
        for current in (3, 5):
            self.assertEqual(replies[current]["result"]["resultType"], "complete")


class CancellationTests(unittest.TestCase):
    """notifications/cancelled: the server sends nothing more for that request; a stale or bad one is ignored."""

    def test_a_cancelled_call_gets_no_answer_even_when_its_handler_finishes(self):
        release, finished = threading.Event(), []

        def slow(arguments, meta):
            release.wait(5)
            finished.append(True)
            return {"done": True}

        def go(arguments, meta):
            release.set()
            return {}

        tools = [Tool("slow", "Wait for go.", {"type": "object"}, slow), Tool("go", "Release slow.", {"type": "object"}, go)]
        replies = exchange(initialize("2025-11-25"), request(2, "tools/call", {"name": "slow"}),
                           {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 2, "reason": "timeout"}},
                           request(3, "tools/call", {"name": "go"}),  # read after the cancellation, so slow returns after it
                           tools=tools)
        self.assertEqual(sorted(r["id"] for r in replies), [1, 3])
        self.assertEqual(finished, [True])  # the handler ran to its end; only its answer was dropped

    def test_a_cancellation_for_no_running_call_is_ignored_and_the_id_stays_usable(self):
        replies = exchange(initialize("2025-11-25"),
                           *({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": params}
                             for params in ({"requestId": 9}, {"requestId": [9]}, {"requestId": True}, {}, "x")),
                           request(9, "tools/call", {"name": "echo"}))
        self.assertEqual(sorted(r["id"] for r in replies), [1, 9])

    def test_a_cancellation_after_the_answer_does_not_drop_a_later_call_that_reuses_the_id(self):
        (r_in, w_in), (r_out, w_out) = os.pipe(), os.pipe()
        stdin, feed, stdout, answers = open(r_in, "rb"), open(w_in, "wb"), open(w_out, "wb"), open(r_out, "rb")
        # Write ends first: a thread still reading either pipe sees EOF and lets go of its stream before it is closed.
        self.addCleanup(lambda: [stream.close() for stream in (feed, stdout, answers, stdin)])
        server = threading.Thread(target=serve, args=(TOOLS,), kwargs={"stdin": stdin, "stdout": stdout}, daemon=True)
        server.start()

        def send(*messages):
            feed.write(b"".join(json.dumps(m).encode() + b"\n" for m in messages))
            feed.flush()

        send(initialize("2025-11-25"), request(5, "tools/call", {"name": "echo"}))
        self.assertEqual([json.loads(read_line(answers))["id"] for _ in range(2)], [1, 5])  # call 5 is over
        send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 5}},
             request(5, "tools/call", {"name": "echo"}))
        self.assertEqual(json.loads(read_line(answers))["id"], 5)
        feed.close()
        server.join(5.0)
        self.assertFalse(server.is_alive())


INITIALIZED = {"jsonrpc": "2.0", "method": "notifications/initialized"}
LIST_CHANGED = {"jsonrpc": "2.0", "method": "notifications/roots/list_changed"}


def with_roots(mid=1):
    """initialize from a client that declares the roots capability."""
    message = initialize("2025-11-25", mid)
    message["params"]["capabilities"] = {"roots": {"listChanged": True}}
    return message


def listed(*uris):
    return {"roots": [{"uri": uri, "name": uri.rsplit("/", 1)[-1]} for uri in uris]}


class _Session:
    """serve() on a thread over real pipes, for a test that reads each line and answers the server's own requests."""

    def __init__(self, test, roots):
        from agent_huddle.mcp_stdio import Roots
        self.test, self.roots = test, Roots() if roots is None else roots
        tools = [Tool("roots", "Return the client's roots.", {"type": "object"},
                      lambda arguments, meta: {"roots": list(self.roots.uris())})]
        (r_in, w_in), (r_out, w_out) = os.pipe(), os.pipe()
        self.feed, stdout, self.answers, stdin = open(w_in, "wb"), open(w_out, "wb"), open(r_out, "rb"), open(r_in, "rb")
        # Write ends first: a thread still reading either pipe sees EOF and lets go of its stream before it is closed.
        test.addCleanup(lambda: [stream.close() for stream in (self.feed, stdout, self.answers, stdin)])
        self.server = threading.Thread(target=serve, args=(tools,),
                                       kwargs={"stdin": stdin, "stdout": stdout, "roots": self.roots}, daemon=True)
        self.server.start()
        test.addCleanup(self.server.join, 5.0)

    def send(self, *messages):
        self.feed.write(b"".join(json.dumps(m).encode() + b"\n" for m in messages))
        self.feed.flush()

    def next(self, timeout=5.0):
        return json.loads(read_line(self.answers, timeout))

    def call(self, mid):
        """Call the roots tool; its answer, once it comes."""
        self.send(request(mid, "tools/call", {"name": "roots"}))
        return self.next()

    def asked(self):
        """The next line, which must be a roots/list request."""
        message = self.next()
        self.test.assertEqual((message.get("method"), message.get("params", {})), ("roots/list", {}), message)
        return message["id"]

    def answer(self, rid, result):
        self.send({"jsonrpc": "2.0", "id": rid, "result": result})

    def end(self):
        self.feed.close()
        self.server.join(5.0)


class RootsTests(unittest.TestCase):
    """roots/list: the server asks a client that declared the capability, once initialized and on each list change,
    and a tool call that needs the roots waits for the answer, up to a timeout. Only the answer to the request it
    sent counts; nothing in a tool call's arguments or _meta does."""

    def session(self, roots=None):
        return _Session(self, roots)

    def uris(self, reply):
        self.assertIs(reply["result"]["isError"], False, reply)
        return reply["result"]["structuredContent"]["roots"]

    def start(self):
        """A handshake with a roots-capable client, answering the first request with file:///first."""
        session = self.session()
        session.send(with_roots())
        self.assertEqual(session.next()["id"], 1)
        session.send(request(2, "ping"))  # not asked before notifications/initialized
        self.assertEqual(session.next(), {"jsonrpc": "2.0", "id": 2, "result": {}})
        session.send(INITIALIZED)
        rid = session.asked()
        session.answer(rid, listed("file:///first"))
        self.assertEqual(self.uris(session.call(3)), ["file:///first"])
        return session, rid

    def test_the_roots_are_asked_for_once_initialized_and_a_call_waits_for_the_answer(self):
        session = self.session()
        session.send(with_roots())
        self.assertEqual(session.next()["id"], 1)
        session.send(INITIALIZED, request(2, "tools/call", {"name": "roots"}))  # the call comes before the answer
        rid = session.asked()
        self.assertIsInstance(rid, str)
        session.answer(rid, listed("file:///first", "file:///second"))
        self.assertEqual(self.uris(session.next()), ["file:///first", "file:///second"])
        session.end()

    def test_a_list_change_asks_again_and_its_answer_replaces_the_roots(self):
        session, first = self.start()
        session.send(LIST_CHANGED, request(4, "tools/call", {"name": "roots"}))
        again = session.asked()
        self.assertNotEqual(again, first)
        session.answer(first, listed("file:///stale"))  # an earlier request's answer counts for nothing
        session.answer(again, listed("file:///second"))
        self.assertEqual(self.uris(session.next()), ["file:///second"])
        session.end()

    def test_nothing_is_asked_of_a_client_without_the_capability_or_by_a_caller_without_roots(self):
        from agent_huddle.mcp_stdio import Roots
        call = request(2, "tools/call", {"name": "echo"})
        cases = {"no capability": ([initialize("2025-11-25"), INITIALIZED, LIST_CHANGED, call], Roots()),
                 "no roots to fill": ([with_roots(), INITIALIZED, LIST_CHANGED, call], None),
                 "modern client": ([modern(2, "tools/call", {"name": "echo"},
                                           {**MODERN_META, "io.modelcontextprotocol/clientCapabilities": {"roots": {}}}),
                                    LIST_CHANGED], Roots())}
        for case, (messages, roots) in cases.items():
            with self.subTest(case=case):
                replies = exchange(*messages, roots=roots)
                self.assertTrue(all("method" not in reply for reply in replies), replies)
                self.assertEqual(sorted(reply["id"] for reply in replies), [1, 2] if case != "modern client" else [2])
                if roots is not None:
                    self.assertEqual(roots.uris(), ())

    def test_an_unanswered_request_is_cancelled_after_the_timeout_and_the_call_goes_on(self):
        from agent_huddle import mcp_stdio
        with mock.patch.object(mcp_stdio, "ROOTS_TIMEOUT", 0.3):
            session = self.session()
            session.send(with_roots())
            session.next()
            started = time.monotonic()
            session.send(INITIALIZED, request(2, "tools/call", {"name": "roots"}))
            rid = session.asked()
            lines = [session.next(), session.next()]  # the cancellation and the call's answer, in either order
            # Windows Python 3.12 measures monotonic time in ticks that can span several milliseconds.
            tick = time.get_clock_info("monotonic").resolution
            self.assertGreaterEqual(time.monotonic() - started, mcp_stdio.ROOTS_TIMEOUT - tick)
            [cancelled] = [line for line in lines if "method" in line]
            self.assertEqual(cancelled, {"jsonrpc": "2.0", "method": "notifications/cancelled",
                                         "params": {"requestId": rid, "reason": "timed out"}})
            [answer] = [line for line in lines if "id" in line]
            self.assertEqual(self.uris(answer), [])
            session.answer(rid, listed("file:///late"))  # too late: it counts for nothing and gets no reply
            self.assertEqual(self.uris(session.call(3)), [])
            session.end()

    def test_a_malformed_answer_ends_the_wait_and_keeps_the_roots_it_had(self):
        session, _ = self.start()
        for mid, (case, result) in enumerate({
                "an error": None, "a result that is not an object": ["file:///x"], "no roots": {},
                "roots that are not a list": {"roots": "file:///x"}}.items(), start=4):
            with self.subTest(case=case):
                session.send(LIST_CHANGED)
                rid = session.asked()
                if result is None:
                    session.send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "no roots"}})
                else:
                    session.answer(rid, result)
                started = time.monotonic()
                self.assertEqual(self.uris(session.call(mid)), ["file:///first"])  # the next line: no reply to it
                self.assertLess(time.monotonic() - started, 2)
        session.end()

    def test_only_an_exact_answer_to_the_pending_request_counts_and_entries_without_a_uri_are_skipped(self):
        session, first = self.start()
        session.send(LIST_CHANGED, request(4, "tools/call", {"name": "roots"}))
        rid = session.asked()
        for ignored in ({"jsonrpc": "2.0", "id": first, "result": listed("file:///old")},
                        {"id": rid, "result": listed("file:///no-version")},
                        {"jsonrpc": "2.0", "id": [rid], "result": listed("file:///list-id")},
                        {"jsonrpc": "2.0", "id": rid + "x", "result": listed("file:///other-id")}):
            session.send(ignored)
        session.answer(rid, {"roots": [{"uri": 5}, "file:///bare", {"name": "no uri"}, {"uri": "file:///kept"}]})
        self.assertEqual(self.uris(session.next()), ["file:///kept"])  # the next line: none of them was answered
        session.end()


class BackpressureTests(unittest.TestCase):
    """A host that keeps sending requests but stops reading stdout: past a fixed number of waiting answers the server
    reads no further request, so the host's own pipe fills and the server's memory stays bounded. Reading resumes
    once the answers are sent."""

    def test_requests_stop_being_read_while_answers_wait_and_are_all_answered_once_stdout_is_read(self):
        r_in, w_in = os.pipe()
        stdin, out = open(r_in, "rb"), Stalled()
        self.addCleanup(stdin.close)
        self.addCleanup(out.resume.set)
        server = threading.Thread(target=serve, args=(TOOLS,), kwargs={"stdin": stdin, "stdout": out}, daemon=True)
        server.start()
        feeder, fed = feed(w_in, pings(400))
        self.assertFalse(fed.wait(0.5), "every request was read while no answer could be sent")
        out.resume.set()  # the host reads stdout again
        self.assertTrue(fed.wait(5.0))
        feeder.join(5.0)
        os.close(w_in)
        server.join(5.0)
        self.assertFalse(server.is_alive())
        self.assertEqual([json.loads(line)["id"] for line in out.getvalue().splitlines()], list(range(400)))

    def test_once_stdout_has_failed_waiting_answers_are_dropped_and_do_not_stop_the_reading(self):
        # Nobody can receive them, so they must not hold up the requests behind them, nor the EOF that ends serve().
        self.assertEqual(exchange(*(request(i, "ping") for i in range(200)), out=Closed()), [])


class GivenStreamTests(unittest.TestCase):
    """The stdin and stdout a caller hands to serve(), buffered or not."""

    def test_an_unbuffered_stdin_is_read_with_read_as_it_has_no_read1(self):
        r_in, w_in = os.pipe()
        os.write(w_in, b"".join(json.dumps(m).encode() + b"\n" for m in (initialize("2025-11-25"), request(2, "ping"))))
        os.close(w_in)
        out, raised = io.BytesIO(), []

        def run(stdin):
            try:
                serve(TOOLS, stdin=stdin, stdout=out)
            except BaseException as error:
                raised.append(error)

        with open(r_in, "rb", buffering=0) as stdin:  # io.FileIO, as from open(fd, "rb", buffering=0)
            self.assertFalse(hasattr(stdin, "read1"))
            server = threading.Thread(target=run, args=(stdin,), daemon=True)
            server.start()
            server.join(5.0)
            self.assertFalse(server.is_alive())
        self.assertEqual(raised, [])
        self.assertEqual([json.loads(line)["id"] for line in out.getvalue().splitlines()], [1, 2])


class ShutdownTests(unittest.TestCase):
    """A host ends a stdio server by closing its stdin, then by SIGTERM; Codex never sends SIGKILL. Each must end the
    process within a second even while a tool call runs or the host has stopped reading stdout, so an orphaned adapter
    never keeps holding a seat."""

    def spawn(self, *messages):
        proc = subprocess.Popen([sys.executable, "-B", "-c", DRIVER, "report"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, env={**os.environ, "PYTHONPATH": str(SRC)})
        self.addCleanup(self.stop, proc)
        proc.stdin.write(b"".join(json.dumps(m).encode() + b"\n" for m in messages))
        proc.stdin.flush()
        return proc

    def start(self):
        proc = self.spawn(initialize("2025-11-25"), request(2, "tools/call", {"name": "hang"}), request(3, "ping"))
        # The ping is answered while the call still runs: the reader is free to see EOF.
        self.assertEqual([json.loads(read_line(proc.stdout))["id"] for _ in range(2)], [1, 3])
        return proc

    # Answers far bigger than a pipe holds: a tool's, sent from its call's thread, and an error, sent from the thread
    # that reads requests (-32022 names the requested version, here half a mebibyte long).
    UNREAD = {"a tool answer": modern(1, "tools/call", {"name": "big"}),
              "an error answer": modern(1, "tools/list", meta={**MODERN_META,
                                                               "io.modelcontextprotocol/protocolVersion": "x" * (1 << 19)})}

    def start_stalled(self, message):
        """A host that stopped reading stdout once the answer to `message` had started to come."""
        proc = self.spawn(message)
        box = queue.Queue()  # one byte straight from the pipe; nobody reads the rest
        threading.Thread(target=lambda: box.put(os.read(proc.stdout.fileno(), 1)), daemon=True).start()
        self.assertEqual(box.get(timeout=5.0), b"{")
        return proc

    @staticmethod
    def stop(proc):
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            stream.close()

    def assert_ends_within_a_second(self, proc):
        try:
            proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            self.fail("the server was still running a second later")
        self.assertEqual(proc.stderr.read(), b"served\n")  # serve() returned, so the caller's cleanup runs

    def test_stdin_eof_ends_the_server_within_a_second_while_a_call_runs(self):
        proc = self.start()
        proc.stdin.close()
        self.assert_ends_within_a_second(proc)

    @unittest.skipIf(os.name == "nt", "POSIX signals: a Windows host ends a process with TerminateProcess")
    def test_sigterm_ends_the_server_within_a_second_while_a_call_runs(self):
        proc = self.start()
        proc.send_signal(signal.SIGTERM)
        self.assert_ends_within_a_second(proc)

    @unittest.skipIf(os.name == "nt", "POSIX signals: a Windows host closes stdin, then ends the process")
    def test_sigint_ends_the_server_as_sigterm_does_while_a_call_runs(self):
        # Claude Code sends SIGINT, then SIGKILL 500 ms later. Unhandled, it would raise KeyboardInterrupt, and serve()
        # would not return to the caller's cleanup.
        proc = self.start()
        proc.send_signal(signal.SIGINT)
        self.assert_ends_within_a_second(proc)

    def test_stdin_eof_ends_the_server_within_a_second_while_stdout_is_not_read(self):
        for answer, message in self.UNREAD.items():
            with self.subTest(answer=answer):
                proc = self.start_stalled(message)
                proc.stdin.close()
                self.assert_ends_within_a_second(proc)

    def test_nothing_more_goes_out_once_serve_has_returned(self):
        out = Stalled()
        self.assertEqual(exchange(initialize("2025-11-25"), request(2, "ping"), out=out), [])  # returned while stalled
        out.resume.set()  # the host reads again: the write under way finishes, and the queued ping answer stays
        out.writer.join(5.0)
        self.assertEqual([json.loads(line)["id"] for line in out.getvalue().splitlines()], [1])

    @unittest.skipIf(os.name == "nt", "POSIX signals: a Windows host ends a process with TerminateProcess")
    def test_serve_puts_back_the_sigterm_and_sigint_handlers_it_found(self):
        def previous(signum, frame):
            pass

        def overdue(signum, frame):
            raise AssertionError("serve() was still running 5 s after its stdin ended")

        self.addCleanup(signal.signal, signal.SIGTERM, signal.signal(signal.SIGTERM, previous))
        self.addCleanup(signal.signal, signal.SIGINT, signal.signal(signal.SIGINT, previous))
        self.addCleanup(signal.signal, signal.SIGALRM, signal.signal(signal.SIGALRM, overdue))
        self.addCleanup(signal.setitimer, signal.ITIMER_REAL, 0)
        signal.setitimer(signal.ITIMER_REAL, 5.0)  # serve() runs on the main thread here, so no join can time it out
        serve(TOOLS, stdin=io.BytesIO(b""), stdout=io.BytesIO())  # the main thread is where it sets its own handler
        self.assertIs(signal.getsignal(signal.SIGTERM), previous)
        self.assertIs(signal.getsignal(signal.SIGINT), previous)

    @unittest.skipIf(os.name == "nt", "POSIX signals: a Windows host ends a process with TerminateProcess")
    def test_sigterm_ends_the_server_within_a_second_while_stdout_is_not_read(self):
        for answer, message in self.UNREAD.items():
            with self.subTest(answer=answer):
                proc = self.start_stalled(message)
                proc.send_signal(signal.SIGTERM)
                self.assert_ends_within_a_second(proc)

    @unittest.skipIf(os.name == "nt", "POSIX signals: a Windows host ends a process with TerminateProcess")
    def test_sigterm_ends_the_server_within_a_second_while_it_has_stopped_reading_requests(self):
        proc = self.start_stalled(self.UNREAD["a tool answer"])
        feeder, fed = feed(proc.stdin.fileno(), pings(400))
        self.assertFalse(fed.wait(0.5), "every request was read while no answer could be sent")
        proc.send_signal(signal.SIGTERM)
        self.assert_ends_within_a_second(proc)
        feeder.join(5.0)  # its write fails once the server is gone: done before the cleanup closes the pipe
        self.assertFalse(feeder.is_alive())


@unittest.skipUnless(HAS_SDK, "install the optional [mcp] SDK extra for the conformance tests")
class SdkConformanceTests(unittest.TestCase):
    """The official SDK client against this stdlib server, as hosts run it: a child process on stdio."""

    def connect(self, mode):
        params = StdioServerParameters(command=sys.executable, args=["-B", "-c", DRIVER],
                                       env={"PYTHONPATH": str(SRC), "PYTHONDONTWRITEBYTECODE": "1"})
        return Client(params, mode=mode)

    def check(self, mode, version):
        async def check():
            async with self.connect(mode) as client:
                self.assertEqual(client.protocol_version, version)
                self.assertEqual(client.server_info.name, "agent-huddle")
                self.assertEqual([t.name for t in (await client.list_tools()).tools], ["echo", "fail", "hang", "big"])
                called = await client.call_tool("echo", {"channel": "work"})
                self.assertFalse(called.is_error)
                self.assertEqual(called.structured_content, {"arguments": {"channel": "work"}})
                failed = await client.call_tool("fail", {})
                self.assertTrue(failed.is_error)
                self.assertEqual(failed.content[0].text, "message unavailable")
        asyncio.run(check())

    def test_legacy_mode_negotiates_2025_11_25_and_calls_a_tool(self):
        self.check("legacy", "2025-11-25")

    def test_auto_mode_probes_server_discover_and_stays_on_2026_07_28(self):
        self.check("auto", "2026-07-28")


if __name__ == "__main__":
    unittest.main()
