"""MCP over stdio with the standard library only: newline-delimited JSON-RPC 2.0 on stdin and stdout.

The caller passes the tool table; this module owns only the wire. It is dual-era, which the 2026-07-28 versioning
page allows: a legacy client opens with `initialize` (2025-06-18 or 2025-11-25) and the process keeps the negotiated
version; a modern client (2026-07-28) names the version in every request's `_meta`, may ask `server/discover` first,
and is served request by request with no handshake. Bad input gets a JSON-RPC error and the next line is served.
Nothing is written to stderr.

Spec: https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle (initialize, version negotiation),
https://modelcontextprotocol.io/specification/2025-11-25/basic/transports (stdio framing),
https://modelcontextprotocol.io/specification/2026-07-28/basic/versioning (per-request version, -32022, dual-era),
https://modelcontextprotocol.io/specification/2026-07-28/basic/index (`_meta` keys, `resultType`, error codes),
https://modelcontextprotocol.io/specification/2026-07-28/server/discover and
https://modelcontextprotocol.io/specification/2026-07-28/server/utilities/caching (`ttlMs`, `cacheScope`).
"""
from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
import json
import sys
from typing import Any, BinaryIO

from . import __version__

LEGACY_VERSIONS = ("2025-11-25", "2025-06-18")  # newest first: the counter-offer for any other requested version
MODERN_VERSIONS = ("2026-07-28",)
SERVER_INFO = {"name": "agent-huddle", "version": __version__}
CAPABILITIES = {"tools": {"listChanged": False}}
MAX_LINE = 1 << 20  # bytes in one message, newline excluded; a longer line is refused unread

PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS = -32700, -32600, -32601, -32602
UNSUPPORTED_VERSION = -32022  # MCP's UnsupportedProtocolVersion (2026-07-28)

# Reserved `_meta` keys. A request carrying the version key is modern; the server stamps its identity on modern results.
VERSION_KEY = "io.modelcontextprotocol/protocolVersion"
CLIENT_CAPABILITIES_KEY = "io.modelcontextprotocol/clientCapabilities"
SERVER_INFO_KEY = "io.modelcontextprotocol/serverInfo"
# Required on the cacheable results (server/discover, tools/list): immediately stale and never shared, because the
# tool table and instructions belong to one installation and may change between calls.
CACHE_HINTS = {"ttlMs": 0, "cacheScope": "private"}


class ToolError(Exception):
    """Raised by a handler for a failure the model should read: its message becomes an `isError` result."""


class RpcError(Exception):
    """A JSON-RPC error answer to the request at hand."""

    def __init__(self, code: int, message: str, data: Any = None):
        super().__init__(message)
        self.code, self.message, self.data = code, message, data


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


def _error(mid: str | int | None, code: int, message: str, data: Any = None) -> dict:
    error = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": mid, "error": error}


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
        try:
            message = json.loads(line.decode("utf-8"))
        except (ValueError, RecursionError):  # not UTF-8, not JSON, or nested deeper than the parser goes
            return _error(None, PARSE_ERROR, "Parse error")
        if not isinstance(message, dict):
            return _error(None, INVALID_REQUEST, "Invalid Request: send one request object per line, not a batch")
        mid = message.get("id")
        if "id" in message and (not isinstance(mid, (str, int)) or isinstance(mid, bool)):
            return _error(None, INVALID_REQUEST, "Invalid Request: an id is a string or an integer")
        method = message.get("method")
        if message.get("jsonrpc") != "2.0" or not isinstance(method, str):
            return _error(mid, INVALID_REQUEST, 'Invalid Request: needs "jsonrpc": "2.0" and a method name')
        if "id" not in message:
            return None  # A notification: the receiver must not answer.
        try:
            params = message.get("params", {})
            if not isinstance(params, dict):
                raise RpcError(INVALID_PARAMS, "Invalid params: params is an object")
            return {"jsonrpc": "2.0", "id": mid, "result": self.request(method, params)}
        except RpcError as error:
            return _error(mid, error.code, error.message, error.data)

    def request(self, method: str, params: dict) -> dict:
        meta = params.get("_meta", {})
        if not isinstance(meta, dict):
            raise RpcError(INVALID_PARAMS, "Invalid params: _meta is an object")
        if VERSION_KEY in meta:
            return self.modern(method, params, meta)
        if method == "initialize":
            return self.initialize(params)
        if method == "ping":
            return {}
        if method not in ("tools/list", "tools/call", "server/discover"):
            raise RpcError(METHOD_NOT_FOUND, f"Method not found: {method}")
        if method == "server/discover" or self.legacy is None:
            # Neither era: no handshake yet and no version in _meta, which a modern request must carry.
            raise RpcError(INVALID_PARAMS, f"Invalid params: {method} needs {VERSION_KEY} in _meta"
                           + ("" if method == "server/discover" else ", or initialize first"))
        if method == "tools/list":
            return {"tools": [tool.listing() for tool in self.tools.values()]}
        return self.call(params, meta)

    def modern(self, method: str, params: dict, meta: dict) -> dict:
        """A 2026-07-28 request, served on its own: it names its version and capabilities, and needs no handshake."""
        version = meta[VERSION_KEY]
        if not isinstance(version, str):
            raise RpcError(INVALID_PARAMS, f"Invalid params: {VERSION_KEY} is a string")
        if version not in MODERN_VERSIONS:  # Handshake-era versions are negotiated by initialize, never per request.
            raise RpcError(UNSUPPORTED_VERSION, "Unsupported protocol version",
                           {"supported": [*MODERN_VERSIONS, *LEGACY_VERSIONS], "requested": version})
        if not isinstance(meta.get(CLIENT_CAPABILITIES_KEY), dict):
            raise RpcError(INVALID_PARAMS, f"Invalid params: _meta needs {CLIENT_CAPABILITIES_KEY}")
        if method == "server/discover":
            result = {"supportedVersions": [*MODERN_VERSIONS, *LEGACY_VERSIONS], "capabilities": CAPABILITIES}
            if self.instructions is not None:
                result["instructions"] = self.instructions
            result.update(CACHE_HINTS)
        elif method == "tools/list":
            result = {"tools": [tool.listing() for tool in self.tools.values()], **CACHE_HINTS}
        elif method == "tools/call":
            result = self.call(params, meta)
        else:  # ping and initialize are not 2026-07-28 methods
            raise RpcError(METHOD_NOT_FOUND, f"Method not found: {method}")
        return {"resultType": "complete", **result, "_meta": {SERVER_INFO_KEY: SERVER_INFO}}

    def initialize(self, params: dict) -> dict:
        requested = params.get("protocolVersion")
        if not isinstance(requested, str):
            raise RpcError(INVALID_PARAMS, "Invalid params: initialize needs a protocolVersion string")
        self.legacy = requested if requested in LEGACY_VERSIONS else LEGACY_VERSIONS[0]
        result = {"protocolVersion": self.legacy, "capabilities": CAPABILITIES, "serverInfo": SERVER_INFO}
        if self.instructions is not None:
            result["instructions"] = self.instructions
        return result

    def call(self, params: dict, meta: dict) -> dict:
        name, arguments = params.get("name"), params.get("arguments")
        if not isinstance(name, str):
            raise RpcError(INVALID_PARAMS, "Invalid params: tools/call needs a tool name")
        tool = self.tools.get(name)
        if tool is None:
            raise RpcError(INVALID_PARAMS, f"Unknown tool: {name}")
        if arguments is None:
            arguments = {}  # absent or null: no arguments
        if not isinstance(arguments, dict):
            raise RpcError(INVALID_PARAMS, "Invalid params: arguments is an object")
        return self.outcome(tool, arguments, meta)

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


def _lines(source: BinaryIO) -> Iterator[bytes | None]:
    """Each line of `source` until EOF, or None in place of a line over MAX_LINE, which is skipped without parsing."""
    while line := source.readline(MAX_LINE + 1):
        if len(line) <= MAX_LINE or line.endswith(b"\n"):
            yield line
            continue
        while line and not line.endswith(b"\n"):
            line = source.readline(MAX_LINE)
        yield None


def serve(tools: Sequence[Tool], *, instructions: str | None = None, stdin: BinaryIO | None = None,
          stdout: BinaryIO | None = None) -> None:
    """Answer MCP requests from stdin on stdout until stdin ends."""
    source = sys.stdin.buffer if stdin is None else stdin
    server = _Server(tools, instructions, sys.stdout.buffer if stdout is None else stdout)
    for line in _lines(source):
        if line is None:
            response = _error(None, INVALID_REQUEST, f"Invalid Request: a message is at most {MAX_LINE} bytes")
        elif line.strip():
            response = server.handle(line)
        else:
            continue  # A blank line carries no message.
        if response is not None:
            server.write(response)
