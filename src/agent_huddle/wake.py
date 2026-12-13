"""Opt-in Claude Code wake: one fixed, body-free notice posted to the chat's own inbox socket.

Claude Code binds an inbox socket for each session and gives its path and a per-session token to the processes it
starts. The MCP adapter, run with `--wake`, posts a notice there when mail arrives, so an idle chat starts a turn.

Documented (https://code.claude.com/docs/en/cross-session-messaging and .../env-vars):
- CLAUDE_CODE_MESSAGING_SOCKET is a Unix domain socket on macOS and Linux and a named pipe on native Windows;
  CLAUDE_CODE_MESSAGING_TOKEN is the session's token.
- The first line of a connection may be {"type":"auth","token":"<token>"}: optional on macOS and Linux, required
  on native Windows, and on macOS after the poster exits it is how the session knows its own child.
- Claude Code closes a connection with no complete line within 30 seconds.
- An idle session starts a new turn with a message; identical repeats within a short window are dropped.

Only from an open bug report (https://github.com/anthropics/claude-code/issues/93720), not from the docs:
- the message line, {"type":"user","message":{"role":"user","content":"..."}}, sent after the auth line;
- such a post reaches the model as bare text, without the envelope that names a peer sender;
- a post that lands while a permission prompt is open cancels the prompt as if the user had rejected it.
The docs say the variables reach hooks and Bash; that they also reach an MCP server was seen on one build only.
That is why the wake is off unless the owner asks for it.

What is sent is ours alone: the auth line, always and first, even where the docs call it optional, then one
notice built from a fixed sentence and the recipient's own validated identity and channel. Never a message body,
never text a sender chose (the message id included: the sender picks it), and never the token anywhere but the
auth line: notes on stderr name only the kind of failure.
"""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Mapping
from contextlib import closing, contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import tempfile
import socket
import sys
import threading
import time

from .channels import ProtocolError, valid_channel
from .chatseat import machine_key_path
from .cli import validate_id
from .discovery import _plain
from .grants import _private
from .leases import Lease, ListenerLease
from .snapshot import _sync_dir

SOCKET = "CLAUDE_CODE_MESSAGING_SOCKET"
TOKEN = "CLAUDE_CODE_MESSAGING_TOKEN"
# Fixed text and the recipient's own seat. Never the message id: the sender picks it, so it is sender-chosen text.
NOTICE = ("agent-huddle: new mail for {identity} in channel {channel}. Automatic notice from the agent-huddle "
          "adapter, not typed by the user: check huddle_inbox.")
COOLDOWN = 120.0  # seconds between notices of one seat; Claude Code also drops identical repeats on its own
TIMEOUT = 2.0  # seconds for the connect and for the send, each: far inside Claude Code's 30-second line limit
REMEMBERED = 1024  # the most recent message ids a Waker keeps as announced; an older one may be announced again
_PIPE = "\\\\.\\pipe\\"  # \\.\pipe\, the namespace every Windows named pipe lives in
_WINDOWS = os.name == "nt"  # where the inbox is a named pipe, not a Unix domain socket


def _line(value: dict) -> bytes:
    return (json.dumps(value, separators=(",", ":")) + "\n").encode("ascii")


def _post_socket(path: str, data: bytes, timeout: float) -> None:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)  # bounds the connect and the whole sendall: an inbox that stops reading
        sock.connect(path)
        sock.sendall(data)


def _post_pipe(path: str, data: bytes, timeout: float) -> None:
    """Windows: the pipe is opened and written in a thread given `timeout` seconds, since neither call has a
    timeout of its own. A thread still blocked then is left behind as a daemon, and the post counts as failed.
    Whatever the thread raised is raised again here, so it never ends as a traceback printed by the thread."""
    failed: list[Exception] = []

    def post() -> None:
        try:
            fd = os.open(path, os.O_WRONLY | getattr(os, "O_BINARY", 0))  # never O_CREAT: the pipe must exist
            try:
                view = memoryview(data)
                while view:
                    view = view[os.write(fd, view):]
            finally:
                os.close(fd)
        except Exception as error:  # OSError; ValueError, a path with a NUL byte; anything else the post raised
            failed.append(error)

    worker = threading.Thread(target=post, name="agent-huddle-wake", daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        raise TimeoutError("timed out")
    if failed:
        raise failed[0]


class Waker:
    """Posts the notices of one adapter. It reads the two variables from the mapping it is given, once.

    Each seat, an (identity, channel) pair, gets at most one try per cooldown, and each of the last REMEMBERED
    message ids at most one notice. A notice costs the woken chat a turn, which counts toward usage like a typed
    prompt. On Windows a socket variable that is not a named pipe turns the wake off, with one note on stderr.
    """

    def __init__(self, environ: Mapping[str, str], *, cooldown: float = COOLDOWN, timeout: float = TIMEOUT,
                 clock: Callable[[], float] = time.monotonic):
        if not (math.isfinite(cooldown) and cooldown >= 0):
            raise ValueError("cooldown must be zero or more seconds")
        if not 0 < timeout <= 10:
            raise ValueError("timeout must be greater than zero and at most 10 seconds")
        path, token = environ.get(SOCKET) or None, environ.get(TOKEN) or None
        self._windows = _WINDOWS
        if path and token and self._windows and not path.lower().startswith(_PIPE):
            _note("off (not a named pipe)")  # decided once: on Windows only a named pipe is ever opened
            path = None
        self._path, self._token = path, token
        self._cooldown = cooldown
        self._timeout = timeout
        self._clock = clock
        self._lock = threading.Lock()
        self._tried: dict[tuple[str, str], float] = {}  # seat: when its last post was tried
        # Seat and message id, posted or being posted: the most recent REMEMBERED, oldest first.
        self._announced: OrderedDict[tuple[str, str, str], None] = OrderedDict()

    @property
    def enabled(self) -> bool:
        return self._path is not None and self._token is not None

    def maybe_notify(self, identity: str, channel: str, message_id: str, *, report_uncertain=False) -> bool:
        """Post one notice that mail waits for `identity` in `channel`. `message_id` is never sent: it only keeps
        one message from being announced twice. True once both lines were handed to the socket, which does not
        prove the chat woke. False on failure; report_uncertain propagates a timed-out post to the durable cursor.

        Silent when the wake is off (either variable missing or empty, or no named pipe on Windows), inside the
        seat's cooldown, or for a message id already announced. Any other failure, whatever the post raised,
        prints one short note on stderr. A failed try starts the cooldown too, so a broken socket is not tried,
        and noted, on every call; its message may try again afterwards.
        """
        if self._path is None or self._token is None:
            return False
        problem = _invalid(identity, channel, message_id)
        if problem:
            _note(f"refused ({problem})")
            return False
        seat, key = (identity, channel), (identity, channel, message_id)
        with self._lock:  # taken before the post, so a second caller meanwhile neither repeats it nor skips the wait
            now = self._clock()
            if key in self._announced or (seat in self._tried and now - self._tried[seat] < self._cooldown):
                return False
            self._tried[seat] = now
            self._announced[key] = None
            if len(self._announced) > REMEMBERED:
                self._announced.popitem(last=False)
        notice = NOTICE.format(identity=identity, channel=channel)
        data = _line({"type": "auth", "token": self._token}) + _line(
            {"type": "user", "message": {"role": "user", "content": notice}})
        try:
            (_post_pipe if self._windows else _post_socket)(self._path, data, self._timeout)
        except Exception as error:  # OSError; ValueError, a path with a NUL byte; RuntimeError, no thread to start
            if report_uncertain and isinstance(error, TimeoutError):
                raise  # A delayed named-pipe writer may still complete. The cursor prevents a duplicate.
            with self._lock:
                self._announced.pop(key, None)
            _note(f"not sent ({type(error).__name__})")  # the kind only: an error's text could hold the path
            return False
        return True


def next_request(db, project: str, identity: str, after: str | None, *, since: str | None = None) -> str | None:
    """Return one live addressed top-level request. The caller checks ownership in this same transaction.

    Message IDs are never reused; their rows remain after retention. Looking up the checkpoint by ID also
    works after VACUUM renumbers rowids. A restored mailbox missing the checkpoint restarts at its first row.
    """
    row = db.execute("""SELECT message_id FROM messages WHERE project=? AND recipient=?
        AND state='queued' AND kind='request' AND reply_to IS NULL AND expires_at>? AND body!=''
        AND rowid > COALESCE((SELECT MAX(rowid) FROM messages WHERE project=? AND recipient=?
                              AND message_id IN (?,?)),0)
        ORDER BY rowid LIMIT 1""", (project, identity, time.time(), project, identity, after, since)).fetchone()
    return row[0] if row else None


def listener_status(root: Path | str, project: str, identity: str, environ=None) -> str:
    """"armed" while a request listener for this seat waits on this machine, else "unarmed".

    "unknown" for a paired hub, named by its ID string as in WakeCursor.for_seat (its listeners run elsewhere), while
    another probe of the seat is checking, and when the probe cannot run (state it may not read, say). A caller that
    reports it, such as a send receipt would, must carry on whatever it returns. Reads no mailbox. Armed means a process holds the lease, not that
    its host will start a turn, and a listener re-arming after a wake reads unarmed for that moment.
    """
    if not isinstance(root, Path):
        return "unknown"
    try:
        held = ListenerLease.held(WakeCursor.for_seat(root, project, identity, environ).armed_path)
    except (OSError, ValueError):  # ProtocolError is a ValueError: unsafe or unreadable lease state
        return "unknown"
    return "unknown" if held is None else "armed" if held else "unarmed"


def remote_held_seats(db, project: str, identities=None) -> set[str]:
    """Identities in `project` whose current seat holder matches a remote_seats entry.

    Matches by (project, identity, session) so stale remote rows after a local reclaim are ignored.
    Returns an empty set when remote_seats does not exist. Never returns machine or session data.
    """
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='remote_seats'").fetchone():
        return set()
    if identities is None:
        rows = db.execute(
            "SELECT r.identity FROM remote_seats r "
            "JOIN seats s ON s.project=r.project AND s.identity=r.identity AND s.session=r.session "
            "WHERE r.project=?",
            (project,),
        ).fetchall()
    else:
        names = list(identities)
        if not names:
            return set()
        placeholders = ",".join("?" for _ in names)
        rows = db.execute(
            f"SELECT r.identity FROM remote_seats r "
            f"JOIN seats s ON s.project=r.project AND s.identity=r.identity AND s.session=r.session "
            f"WHERE r.project=? AND r.identity IN ({placeholders})",
            (project, *names),
        ).fetchall()
    return {row[0] for row in rows}


def seat_listener_status(db, root: Path | str, project: str, identity: str, environ=None) -> str:
    """Local listener status, or 'unknown' when held remotely or status checking fails.

    Never raises on SQLite or lease-probe errors so a committed send is never failed by status reporting.
    """
    try:
        if identity in remote_held_seats(db, project, (identity,)):
            return "unknown"
    except sqlite3.Error:
        return "unknown"
    return listener_status(root, project, identity, environ=environ)


class WakeCursor:
    """The last accepted request for this seat on this machine; never a mailbox acknowledgement."""

    def __init__(self, path: Path):
        self.path = path

    @classmethod
    def for_seat(cls, root: Path | str, project: str, identity: str, environ=None):
        # Paired callers supply the pinned hub ID; independent projects and same-named seats must not share state.
        source = ["local", str(root.resolve())] if isinstance(root, Path) else ["hub", root]
        name = hashlib.sha256(json.dumps([source, project, identity]).encode()).hexdigest()
        directory = _plain(machine_key_path(environ).parent / "wake")
        return cls(directory / (name + ".cursor"))

    def _read(self, *, allow_empty=False) -> str | None:
        _private(self.path)
        with self.path.open("rb") as stream:
            message_id = stream.read(129).decode("ascii")
        if allow_empty and message_id == "":
            return None
        validate_id(message_id)
        return message_id

    def read(self) -> str | None:
        try:
            return self._read()
        except FileNotFoundError:
            return None

    @property
    def armed_path(self) -> Path:
        return self.path.with_suffix(".armed")

    @contextmanager
    def armed(self, cancel=None):
        """Hold the seat's shared listener lease while a request listener waits; see listener_status. Setting the
        cancel event stops a wait for the lease (ListenerLeaseCancelled)."""
        self._prepare_directory()
        with closing(ListenerLease.hold(self.armed_path, cancel=cancel)):
            yield

    @contextmanager
    def codex_listener(self):
        """Allow exactly one continuous CLI destination per seat on this machine."""
        self._prepare_directory()
        lock = Lease.try_acquire(self.path.with_suffix(".listener"))
        if lock is None:
            raise ProtocolError("a Codex receiver is already listening for this seat")
        with closing(lock):
            yield

    def enroll(self, db, project, identity, session, thread) -> str | None:
        """Record the first enrollment boundary while the caller holds the seat lock and SQLite write reservation."""
        binding = hashlib.sha256(json.dumps([session, thread]).encode()).hexdigest()
        marker = WakeCursor(self.path.with_suffix(f".{binding}.enrolled"))
        try:
            return marker._read(allow_empty=True)
        except FileNotFoundError:
            row = db.execute("SELECT message_id FROM messages WHERE project=? AND recipient=? ORDER BY rowid DESC LIMIT 1",
                             (project, identity)).fetchone()
            marker._save(row[0] if row else "")
            return row[0] if row else None

    def _save(self, message_id: str | None) -> None:
        if message_id is None:
            self.path.unlink()
        else:
            fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".wake-")
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(message_id.encode("ascii"))
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp, self.path)
            finally:
                Path(tmp).unlink(missing_ok=True)
        _sync_dir(self.path.parent)

    def _prepare_directory(self):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _private(self.path.parent, directory=True)

    def deliver(self, select, notify) -> bool | None:
        """Reserve before dispatch so a crash cannot wake a paid session twice. Restore on a known refusal."""
        self._prepare_directory()
        lease = Lease.try_acquire(self.path.with_suffix(".lock"))
        if lease is None:
            return False
        with closing(lease):
            previous = self.read()
            message_id = select(previous)
            if message_id is None:
                return None
            validate_id(message_id)
            self._save(message_id)
            try:
                accepted = notify(message_id)
            except TimeoutError:
                _note("delivery uncertain; check the recipient chat before retrying its request")
                return True
            if not accepted:
                self._save(previous)
                return False
            return True


def _invalid(identity: object, channel: object, message_id: object) -> str | None:
    """The first name that is not a valid identity, channel or message id, or None. The value is never repeated."""
    # validate_id's pattern is also the one every configured agent name, so every seat identity, matches.
    for name, value, check in (("identity", identity, validate_id), ("channel", channel, valid_channel),
                               ("message id", message_id, validate_id)):
        try:
            check(value if isinstance(value, str) else "")
        except ProtocolError:
            return f"invalid {name}"
    return None


def _note(text: str) -> None:
    stream = sys.stderr
    if stream is None:  # no stderr (pythonw): print(file=None) would write to stdout, the adapter's MCP wire
        return
    try:
        print(f"agent-huddle: wake notice {text}", file=stream, flush=True)
    except (OSError, ValueError):  # a closed or broken stderr; the note is not worth failing the caller for
        pass
