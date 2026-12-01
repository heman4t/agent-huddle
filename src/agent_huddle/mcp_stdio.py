"""MCP over stdio with the standard library only: newline-delimited JSON-RPC 2.0 on stdin and stdout.

The caller passes the tool table; this module owns only the wire. A legacy client opens with `initialize`
(2025-06-18 or 2025-11-25) and the process keeps the negotiated version. Nothing is written to stderr.

Spec: https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle (initialize, version negotiation)
and https://modelcontextprotocol.io/specification/2025-11-25/basic/transports (stdio framing).
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import json
import sys
from typing import Any, BinaryIO

from . import __version__

LEGACY_VERSIONS = ("2025-11-25", "2025-06-18")  # newest first: the counter-offer for any other requested version
SERVER_INFO = {"name": "agent-huddle", "version": __version__}
CAPABILITIES = {"tools": {"listChanged": False}}


class ToolError(Exception):
    """Raised by a handler for a failure the model should read: its message becomes an `isError` result."""


@dataclass(frozen=True)
class Tool:
    """One entry of the caller's tool table. `handler(arguments, meta)` gets the call's arguments and the request's
    `_meta` (both objects, empty when absent) and returns a JSON value."""
    name: str
    description: str
    input_schema: Mapping[str, Any]
    handler: Callable[[dict, dict], Any]
    annotations: Mapping[str, Any] | None = None

    def listing(self) -> dict:
        entry = {"name": self.name, "description": self.description, "inputSchema": dict(self.input_schema)}
        if self.annotations is not None:
            entry["annotations"] = dict(self.annotations)
        return entry


class _Server:
    def __init__(self, tools: Sequence[Tool], instructions: str | None, output: BinaryIO):
        self.tools = {tool.name: tool for tool in tools}
        self.instructions = instructions
        self.output = output
        self.legacy: str | None = None  # the version `initialize` negotiated

    def write(self, message: dict) -> None:
        self.output.write(json.dumps(message, separators=(",", ":")).encode("ascii") + b"\n")
        self.output.flush()

    def handle(self, line: bytes) -> dict | None:
        """One line in; the response to write, or None for a notification."""
        message = json.loads(line.decode("utf-8"))
        if "id" not in message:
            return None  # A notification: the receiver must not answer.
        mid, method, params = message["id"], message["method"], message.get("params", {})
        return {"jsonrpc": "2.0", "id": mid, "result": self.request(method, params)}

    def request(self, method: str, params: dict) -> dict:
        if method == "initialize":
            return self.initialize(params)
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": [tool.listing() for tool in self.tools.values()]}
        if method == "tools/call":
            tool = self.tools[params["name"]]
            return self.outcome(tool, params.get("arguments", {}), params.get("_meta", {}))
        raise NotImplementedError(method)

    def initialize(self, params: dict) -> dict:
        requested = params["protocolVersion"]
        self.legacy = requested if requested in LEGACY_VERSIONS else LEGACY_VERSIONS[0]
        result = {"protocolVersion": self.legacy, "capabilities": CAPABILITIES, "serverInfo": SERVER_INFO}
        if self.instructions is not None:
            result["instructions"] = self.instructions
        return result

    @staticmethod
    def outcome(tool: Tool, arguments: dict, meta: dict) -> dict:
        """The tools/call result. A failure is an `isError` result (a tool execution error in the spec's terms), so the
        model can read it and the loop goes on."""
        try:
            value = tool.handler(dict(arguments), dict(meta))
            text = json.dumps(value)
        except ToolError as error:
            return {"content": [{"type": "text", "text": str(error)}], "isError": True}
        except Exception as error:  # A handler bug: name its type only, since its message may hold private values.
            return {"content": [{"type": "text", "text": f"{tool.name} failed ({type(error).__name__})"}], "isError": True}
        result = {"content": [{"type": "text", "text": text}], "isError": False}
        if isinstance(value, dict):
            result["structuredContent"] = value
        return result


def serve(tools: Sequence[Tool], *, instructions: str | None = None, stdin: BinaryIO | None = None,
          stdout: BinaryIO | None = None) -> None:
    """Answer MCP requests from stdin on stdout until stdin ends."""
    source = sys.stdin.buffer if stdin is None else stdin
    server = _Server(tools, instructions, sys.stdout.buffer if stdout is None else stdout)
    for line in iter(source.readline, b""):
        response = server.handle(line)
        if response is not None:
            server.write(response)
