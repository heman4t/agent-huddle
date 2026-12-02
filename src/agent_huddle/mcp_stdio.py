"""MCP over stdio with the standard library only: newline-delimited JSON-RPC 2.0 on stdin and stdout.

The caller passes the tool table; this module owns only the wire. It is dual-era, which the 2026-07-28 versioning
page allows: a legacy client opens with `initialize` (2025-06-18 or 2025-11-25) and the process keeps the negotiated
version; a modern client (2026-07-28) names the version in every request's `_meta`, may ask `server/discover` first,
and is served request by request with no handshake. Bad input gets a JSON-RPC error and the next line is served.
Each tool call runs on its own thread and one thread writes stdout, so the process ends within a second of stdin EOF,
SIGTERM or SIGINT even mid-call, and even when the host has stopped reading stdout. While more than MAX_UNSENT answers
wait for a host that is not reading them, no further request is read: an EOF behind those unread requests is then
seen only once the host reads again, and SIGTERM or SIGINT, the next step of a host's shutdown, still ends it at once.
Given a Roots object, the server asks a legacy client that declared the roots capability for its roots (roots/list)
once it sends notifications/initialized, and again on notifications/roots/list_changed (see Roots). A message with a
result or an error and no method is a response: it is matched to that request by id and never answered.
Nothing is written to stderr.

Spec: https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle (initialize, version negotiation,
timeouts), https://modelcontextprotocol.io/specification/2025-11-25/client/roots (roots/list, list_changed),
https://modelcontextprotocol.io/specification/2025-11-25/basic/utilities/cancellation,
https://modelcontextprotocol.io/specification/2025-11-25/basic/transports (stdio framing),
https://modelcontextprotocol.io/specification/2026-07-28/basic/versioning (per-request version, -32022, dual-era),
https://modelcontextprotocol.io/specification/2026-07-28/basic/index (`_meta` keys, `resultType`, error codes),
https://modelcontextprotocol.io/specification/2026-07-28/server/discover,
https://modelcontextprotocol.io/specification/2026-07-28/server/utilities/caching (`ttlMs`, `cacheScope`) and
https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/stdio (shutdown: stdin EOF, then SIGTERM).
"""
from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
import json
import os
import queue
import signal
import sys
import threading
import time
from typing import Any, BinaryIO

from . import __version__

LEGACY_VERSIONS = ("2025-11-25", "2025-06-18")  # newest first: the counter-offer for any other requested version
MODERN_VERSIONS = ("2026-07-28",)
SERVER_INFO = {"name": "agent-huddle", "version": __version__}
CAPABILITIES = {"tools": {"listChanged": False}}
MAX_LINE = 1 << 20  # bytes in one message, newline excluded; a longer line is refused unread
# Answers waiting for the writer beyond which no further request is read, until they are sent. A host that keeps
# sending requests but never reads stdout then fills its own pipe, not this process's memory. Small, because each
# waiting answer is held whole and one may run to megabytes; a host that reads stdout never comes near it.
MAX_UNSENT = 64

PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS = -32700, -32600, -32601, -32602
UNSUPPORTED_VERSION = -32022  # MCP's UnsupportedProtocolVersion (2026-07-28)

# Reserved `_meta` keys. A request carrying the version key is modern; the server stamps its identity on modern results.
VERSION_KEY = "io.modelcontextprotocol/protocolVersion"
CLIENT_CAPABILITIES_KEY = "io.modelcontextprotocol/clientCapabilities"
SERVER_INFO_KEY = "io.modelcontextprotocol/serverInfo"
# Required on the cacheable results (server/discover, tools/list): immediately stale and never shared, because the
# tool table and instructions belong to one installation and may change between calls.
CACHE_HINTS = {"ttlMs": 0, "cacheScope": "private"}

_POLL = 0.1  # seconds between main-thread wake-ups, so a SIGTERM that another thread caught is handled at once
_GRACE = 0.25  # seconds that running tool calls get to answer once stdin has ended, and then the writer to send them
_EOF = object()
ROOTS_TIMEOUT = 5.0  # seconds the client has to answer roots/list; then the request is cancelled and calls go on


class ToolError(Exception):
    """Raised by a handler for a failure the model should read: its message becomes an `isError` result."""


class Text(str):
    """A handler's answer sent as this text itself: not JSON-encoded again, and with no structured copy. For a line the
    caller has already escaped, such as a message body inside cli.json_line."""


class RpcError(Exception):
    """A JSON-RPC error answer to the request at hand."""

    def __init__(self, code: int, message: str, data: Any = None):
        super().__init__(message)
        self.code, self.message, self.data = code, message, data


class _Terminated(BaseException):
    """Raised in the main thread by the SIGTERM or SIGINT handler; serve() returns on it. A BaseException, like
    SystemExit."""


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


class Roots:
    """The client's MCP roots as serve() learns them; tool handlers read them with uris().

    Only the client's answer to the latest roots/list request sets them, and only the uri of each root in it: an
    entry that is not an object with a string uri is skipped. An error, a result that holds no list of roots, or no
    answer within ROOTS_TIMEOUT leaves them as they were (none at first); an answer to an earlier request counts for
    nothing. A modern (2026-07-28) client is served request by request, with no handshake, so it is never asked."""

    def __init__(self) -> None:
        self._changed = threading.Condition()
        self._uris: tuple[str, ...] = ()
        self._asked: tuple[str, float] | None = None  # the request whose answer counts, and when it was sent

    def uris(self) -> tuple[str, ...]:
        """The roots now. While a request for them is unanswered, wait for its answer, at most until it times out."""
        with self._changed:
            while self._asked is not None:
                left = self._asked[1] + ROOTS_TIMEOUT - time.monotonic()
                if left <= 0:
                    break
                self._changed.wait(left)
            return self._uris

    def _ask(self, rid: str) -> None:
        with self._changed:
            self._asked = (rid, time.monotonic())

    def _settle(self, rid: object, result: Any) -> bool:
        """End the wait for request rid with its result (None for none); False when rid is not that request."""
        with self._changed:
            if self._asked is None or self._asked[0] != rid:
                return False
            self._asked = None
            roots = result.get("roots") if isinstance(result, dict) else None
            if isinstance(roots, list):
                self._uris = tuple(root["uri"] for root in roots
                                   if isinstance(root, dict) and isinstance(root.get("uri"), str))
            self._changed.notify_all()
            return True


def _error(mid: str | int | None, code: int, message: str, data: Any = None) -> dict:
    error = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": mid, "error": error}


class _Server:
    def __init__(self, tools: Sequence[Tool], instructions: str | None, send: Callable[[bytes], None],
                 roots: Roots | None = None):
        self.tools = {tool.name: tool for tool in tools}
        self.instructions = instructions
        self.send = send  # puts one whole line on stdout; only the writer thread calls it
        self.outbox: queue.Queue = queue.Queue()  # lines for the writer thread, in order; _EOF ends it
        self.taken = threading.Condition()  # notified each time the writer takes a line, for wait_for_room
        self.legacy: str | None = None  # the version `initialize` negotiated
        self.lock = threading.Lock()  # guards running and cancelled
        self.closed = False  # set when serve() returns: the writer sends nothing more
        self.workers: list[threading.Thread] = []
        self.running: set[str | int] = set()  # ids of tool calls not yet answered
        self.cancelled: set[str | int] = set()  # those of them the client cancelled
        self.roots = roots  # filled from the client's answers to roots/list; None: never ask
        self.lists_roots = False  # the legacy client declared the roots capability
        self.asked = 0  # roots/list requests sent; the next one's id counts on from it
        self.timeout: threading.Timer | None = None  # cancels the latest roots/list request unless it is answered

    def write(self, message: dict) -> None:
        """Queue one message for the writer thread. No caller waits on stdout, so a host that stops reading it can
        still end the process by closing stdin or by SIGTERM."""
        self.outbox.put(json.dumps(message, separators=(",", ":")).encode("ascii") + b"\n")

    def drain(self) -> None:
        """The writer thread: each queued line in order, until _EOF or once serve() has returned. A write already under
        way then is the only one that can still finish. Once stdout has failed, later lines are dropped: nobody can
        receive them, and the outbox must still empty, or wait_for_room would stop the reading for good."""
        failed = False
        while (data := self.outbox.get()) is not _EOF and not self.closed:
            with self.taken:
                self.taken.notify()
            if failed:
                continue
            try:
                self.send(data)
            except (OSError, ValueError):  # stdout is closed: nobody is listening any more
                failed = True

    def wait_for_room(self) -> None:
        """Backpressure: while more than MAX_UNSENT answers wait for the writer, wait before reading another request.
        The wait wakes every _POLL, so a SIGTERM still ends serve() at once."""
        with self.taken:
            while self.outbox.qsize() > MAX_UNSENT:
                self.taken.wait(_POLL)

    def start(self, mid: str | int, job: Callable[[], dict]) -> None:
        """Run a tool call beside the reader, which stays free to see EOF; it answers when the handler returns, unless
        the client cancelled it meanwhile. Python cannot stop a thread, so a cancelled handler still runs to its end."""
        def run() -> None:
            result = job()
            with self.lock:
                self.running.discard(mid)
                if mid in self.cancelled:
                    self.cancelled.discard(mid)
                    return
            self.write({"jsonrpc": "2.0", "id": mid, "result": result})
        with self.lock:
            self.running.add(mid)
        worker = threading.Thread(target=run, name=f"mcp-call-{mid}", daemon=True)
        self.workers = [w for w in self.workers if w.is_alive()]
        self.workers.append(worker)
        worker.start()

    def handle(self, line: bytes) -> dict | None:
        """One line in; the response to write now, or None for a notification or a tool call that answers later."""
        try:
            message = json.loads(line.decode("utf-8"))
        except (ValueError, RecursionError):  # not UTF-8, not JSON, or nested deeper than the parser goes
            return _error(None, PARSE_ERROR, "Parse error")
        if not isinstance(message, dict):
            return _error(None, INVALID_REQUEST, "Invalid Request: send one request object per line, not a batch")
        if "method" not in message and ("result" in message or "error" in message):
            self.answered(message)  # a response: answering it could start an endless exchange
            return None
        mid = message.get("id")
        if "id" in message and (not isinstance(mid, (str, int)) or isinstance(mid, bool)):
            return _error(None, INVALID_REQUEST, "Invalid Request: an id is a string or an integer")
        method = message.get("method")
        if message.get("jsonrpc") != "2.0" or not isinstance(method, str):
            return _error(mid, INVALID_REQUEST, 'Invalid Request: needs "jsonrpc": "2.0" and a method name')
        if "id" not in message:
            self.notified(method, message.get("params"))
            return None  # A notification: the receiver must not answer.
        try:
            params = message.get("params", {})
            if not isinstance(params, dict):
                raise RpcError(INVALID_PARAMS, "Invalid params: params is an object")
            answer = self.request(method, params)
        except RpcError as error:
            return _error(mid, error.code, error.message, error.data)
        if callable(answer):
            self.start(mid, answer)
            return None
        return {"jsonrpc": "2.0", "id": mid, "result": answer}

    def notified(self, method: str, params: Any) -> None:
        """A cancellation of a running call drops its answer; a client that lists roots is asked for them once it
        is initialized and whenever they change. Any other, and a cancellation that is malformed or names no running
        call, is ignored, as the cancellation page says."""
        if method in ("notifications/initialized", "notifications/roots/list_changed"):
            if self.lists_roots:
                self.ask_roots()
            return
        if method != "notifications/cancelled" or not isinstance(params, dict):
            return
        cancelled = params.get("requestId")
        if isinstance(cancelled, (str, int)) and not isinstance(cancelled, bool):
            with self.lock:
                if cancelled in self.running:
                    self.cancelled.add(cancelled)

    def ask_roots(self) -> None:
        """Send roots/list. It replaces a request still unanswered, and is cancelled after ROOTS_TIMEOUT unless
        answered first. Runs on the thread that reads requests, so a call read after it waits for its answer."""
        self.asked += 1
        rid = f"roots-{self.asked}"
        self.roots._ask(rid)
        if self.timeout is not None:
            self.timeout.cancel()
        self.timeout = threading.Timer(ROOTS_TIMEOUT, self.expire, (rid,))
        self.timeout.daemon = True
        self.write({"jsonrpc": "2.0", "id": rid, "method": "roots/list"})
        self.timeout.start()

    def expire(self, rid: str) -> None:
        """The timer thread: stop waiting for an unanswered roots/list and tell the client, as the lifecycle page
        asks of a request that timed out."""
        if self.roots._settle(rid, None) and not self.closed:
            self.write({"jsonrpc": "2.0", "method": "notifications/cancelled",
                        "params": {"requestId": rid, "reason": "timed out"}})

    def answered(self, message: dict) -> None:
        """A response from the client. Only one to the pending roots/list counts, and an error answer leaves the roots
        as they were; any other response is dropped."""
        if self.roots is None or message.get("jsonrpc") != "2.0":
            return
        if self.roots._settle(message.get("id"), message.get("result")) and self.timeout is not None:
            self.timeout.cancel()

    def request(self, method: str, params: dict) -> dict | Callable[[], dict]:
        """The result, or for a valid tools/call the job that computes it."""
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

    def modern(self, method: str, params: dict, meta: dict) -> dict | Callable[[], dict]:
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
            job = self.call(params, meta)
            return lambda: self.stamped(job())
        else:  # ping and initialize are not 2026-07-28 methods
            raise RpcError(METHOD_NOT_FOUND, f"Method not found: {method}")
        return self.stamped(result)

    @staticmethod
    def stamped(result: dict) -> dict:
        """A modern result: it says it is complete and who answered."""
        return {"resultType": "complete", **result, "_meta": {SERVER_INFO_KEY: SERVER_INFO}}

    def initialize(self, params: dict) -> dict:
        requested = params.get("protocolVersion")
        if not isinstance(requested, str):
            raise RpcError(INVALID_PARAMS, "Invalid params: initialize needs a protocolVersion string")
        self.legacy = requested if requested in LEGACY_VERSIONS else LEGACY_VERSIONS[0]
        capabilities = params.get("capabilities")
        self.lists_roots = (self.roots is not None and isinstance(capabilities, dict)
                            and isinstance(capabilities.get("roots"), dict))
        result = {"protocolVersion": self.legacy, "capabilities": CAPABILITIES, "serverInfo": SERVER_INFO}
        if self.instructions is not None:
            result["instructions"] = self.instructions
        return result

    def call(self, params: dict, meta: dict) -> Callable[[], dict]:
        """Check a tools/call request now; return the job that runs the handler."""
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
        return lambda: self.outcome(tool, arguments, meta)

    @staticmethod
    def outcome(tool: Tool, arguments: dict, meta: dict) -> dict:
        """The tools/call result. A failure is an `isError` result (a tool execution error in the spec's terms), so the
        model can read it and the loop goes on."""
        try:
            value = tool.handler(dict(arguments), dict(meta))
            # The model reads the characters (the wire line escapes them). NaN and Infinity are not JSON, and a host's
            # strict parser would reject the whole line, so they raise ValueError here and the call fails instead.
            text = str(value) if isinstance(value, Text) else json.dumps(value, ensure_ascii=False, allow_nan=False)
        except ToolError as error:
            return {"content": [{"type": "text", "text": str(error)}], "isError": True}
        # A handler bug, sys.exit() included: name its type only, since its message may hold private values. This runs
        # on the call's own thread, never the main one, so it cannot catch the SIGTERM that ends serve().
        except BaseException as error:
            return {"content": [{"type": "text", "text": f"{tool.name} failed ({type(error).__name__})"}], "isError": True}
        result = {"content": [{"type": "text", "text": text}], "isError": False}
        if isinstance(value, dict):
            result["structuredContent"] = value
        return result


def _lines(read: Callable[[int], bytes]) -> Iterator[bytes | None]:
    """Each line until `read` returns b"" (EOF), or None in place of a line over MAX_LINE, whose bytes are dropped as
    they arrive, never parsed or held whole. The last line may lack its newline."""
    pending, skipping = bytearray(), False
    while chunk := read(65536):
        start = 0
        while (end := chunk.find(b"\n", start)) >= 0:
            if skipping or len(pending) + end - start > MAX_LINE:
                yield None
            else:
                yield bytes(pending + chunk[start:end + 1])
            pending.clear()
            skipping, start = False, end + 1
        if not skipping:
            pending += chunk[start:]
            if len(pending) > MAX_LINE:
                pending.clear()
                skipping = True
    if skipping:
        yield None
    elif pending:
        yield bytes(pending)


def _read(read: Callable[[int], bytes], lines: queue.Queue) -> None:
    """The reader thread: every line onto `lines`, then _EOF. A read error ends input as EOF does."""
    try:
        for line in _lines(read):
            lines.put(line)
    except (OSError, ValueError):
        pass
    lines.put(_EOF)


def _write_all(fd: int, data: bytes) -> None:
    """os.write until all of `data` is out: a pipe may take a large write in parts."""
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view):]


def _next(lines: queue.Queue) -> bytes | None | object:
    while True:
        try:
            return lines.get(timeout=_POLL)
        except queue.Empty:
            pass  # Only the main thread runs signal handlers, and only between waits like this one.


# The signals that end a stdio server: SIGTERM after stdin EOF (the MCP stdio page), and SIGINT, which Claude Code
# sends first, with SIGKILL 500 ms later. Python's own SIGINT handler would raise KeyboardInterrupt wherever the main
# thread was, so the caller's cleanup could be skipped.
STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT)


@contextmanager
def _stop_signals_return() -> Iterator[None]:
    """While serving, SIGTERM or SIGINT makes serve() return as EOF does, so the caller's cleanup runs. Only the main
    thread can set a handler; elsewhere (a test embedding serve) they keep their disposition."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def terminate(signum: int, frame: Any) -> None:
        raise _Terminated

    previous = {signum: signal.signal(signum, terminate) for signum in STOP_SIGNALS}
    try:
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, signal.SIG_DFL if handler is None else handler)


def serve(tools: Sequence[Tool], *, instructions: str | None = None, stdin: BinaryIO | None = None,
          stdout: BinaryIO | None = None, roots: Roots | None = None) -> None:
    """Answer MCP requests from stdin on stdout, then return within a second of stdin EOF, SIGTERM or SIGINT. After EOF,
    running tool calls get a short grace to answer and the writer another to send what is queued; a call still
    running, or a line still queued, after that is abandoned. While more than MAX_UNSENT answers wait unsent, no
    further request is read (see the module docstring for what that means for EOF). With roots, the client's roots
    are kept there for the tools to read; without, the client is never asked for them.

    The process's stdin and stdout are used through their file descriptors: a thread blocked in sys.stdin's or
    sys.stdout's own buffered stream holds that stream's lock, and interpreter shutdown waits for the lock, then
    aborts, before it can exit. Nothing else may write to stdout while serving. A given `stdin` and `stdout`
    (binary streams, as in tests) are used with read1 (read for an unbuffered stdin, which has no read1), write
    and flush."""
    if stdin is None:
        read = partial(os.read, sys.stdin.fileno())
    else:  # Both return what is there, up to the size, waiting only while nothing is.
        read = getattr(stdin, "read1", stdin.read)
    if stdout is None:
        send = partial(_write_all, sys.stdout.fileno())
    else:
        def send(data: bytes) -> None:
            stdout.write(data)
            stdout.flush()
    server = _Server(tools, instructions, send, roots)
    lines: queue.Queue = queue.Queue(maxsize=16)  # bounded: a client that floods waits for the main thread
    threading.Thread(target=_read, args=(read, lines), name="mcp-stdin", daemon=True).start()
    writer = threading.Thread(target=server.drain, name="mcp-stdout", daemon=True)
    writer.start()
    try:
        with _stop_signals_return():
            while True:
                server.wait_for_room()
                if (line := _next(lines)) is _EOF:
                    break
                if line is None:
                    response = _error(None, INVALID_REQUEST, f"Invalid Request: a message is at most {MAX_LINE} bytes")
                elif line.strip():
                    response = server.handle(line)
                else:
                    continue  # A blank line carries no message.
                if response is not None:
                    server.write(response)
            deadline = time.monotonic() + _GRACE
            for worker in server.workers:
                worker.join(max(0.0, deadline - time.monotonic()))
            server.outbox.put(_EOF)  # an answer that comes later is never sent
            writer.join(max(0.0, deadline + _GRACE - time.monotonic()))
    except _Terminated:
        pass
    finally:
        server.closed = True
        if server.timeout is not None:
            server.timeout.cancel()
