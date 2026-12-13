"""Durable, project-scoped local mailbox. Never executes message contents."""
from __future__ import annotations

import argparse
import codecs
import json
import math
import os
import re
import select
import signal
import sqlite3
import stat
import sys
import threading
import time
import uuid
from collections import Counter
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path

from . import parent_exit  # first: it reads the pid of the process that started this one
from .channels import (FINISHED, FINISHED_SQL, MAX_NESTING, ChannelStore, ProtocolError, channel_seats, nesting,
                       parse_seat, prompt, roster)
from .diagnostics import _schema

TRANSITIONS = {
    "queued": frozenset(("received", "failed")),
    "received": frozenset(("running", "failed")),
    "running": frozenset(("completed", "failed")),
    "completed": frozenset(),
    "failed": frozenset(),
}
ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
RETENTION_SECONDS = 86400
# The states a retired message can have, as a retry is told how it ended.
RETIRED_OUTCOMES = {"completed": "finished (completed)", "failed": "finished (failed)", "queued": "expired unclaimed",
                    "withdrawn": "withdrawn by its sender"}
# Before work starts, a sender may withdraw its message: a terminal state, reached outside the ack machine.
WITHDRAWABLE = ("queued", "received")
# What a message asks of its recipient: a note nothing, a request an answer, a handoff each acknowledgement.
KINDS = ("note", "request", "handoff")
# What every message was before kinds existed: it is acknowledged step by step.
DEFAULT_KIND = "handoff"
# Why a request is not completed by an acknowledgement alone, and how to answer it, in each interface's words.
REQUEST_HINT = "message {id} is a request: answer it with {reply}, or {fail}"


class ConfigurationUnreadable(ProtocolError):
    """config.json could not be parsed or validated. A reader can meet a file that is being saved in place, so a
    listener retries this instead of treating it as a roster edit."""


class UnansweredRequest(ProtocolError):
    """An acknowledgement that would complete a request without its answer. The text gives the CLI's commands;
    an MCP server words the same hint with its tools."""

    def __init__(self, message_id: str):
        self.message_id = message_id
        super().__init__(REQUEST_HINT.format(id=message_id, reply=f"send --reply-to {message_id} --complete",
                                             fail="ack failed"))


@dataclass(frozen=True)
class Message:
    project: str
    message_id: str
    sender: str
    recipient: str
    reply_to: str | None
    body: str
    created_at: float
    expires_at: float
    state: str
    updated_at: float
    kind: str

    def payload(self) -> dict:
        return {**asdict(self), "expired": time.time() >= self.expires_at}


MESSAGE_COLUMNS = ", ".join(column.name for column in fields(Message))
MESSAGE_VALUES = ", ".join("?" * len(fields(Message)))


@dataclass(frozen=True)
class Notice:
    project: str
    message_id: str
    recipient: str
    kind: str


@dataclass(frozen=True)
class RetentionResult:
    retired_messages: int
    removed_acknowledgments: int


def validate_route(routes: dict[str, frozenset[str]], project: str, *agents: str) -> None:
    allowed = roster(routes, project)
    for agent in agents:
        _, channel = parse_seat(allowed, agent)
        if channel is not None:
            channel_seats(allowed, channel)


def validate_id(value: str) -> None:
    if not ID_PATTERN.fullmatch(value):
        raise ProtocolError("invalid message id")


def positive_bound(value: float, maximum: float, name: str) -> None:
    if not math.isfinite(value) or not 0 < value <= maximum:
        raise ProtocolError(f"{name} must be greater than zero and at most {maximum}")


# Which adapter chat holds a seat: its session (the chat's derived key), role, host, the fingerprint of the machine
# it runs on, when it last wrote, and whether it holds the seat's lock (1) or still waits for a released
# holder's process to free it (0). The adapter writes the row in the join's transaction; the row goes when its seat
# row does, on any leave (the check is deferred to COMMIT, as the join writes the seat row after this one). A seat
# without a row was joined from the CLI, and no adapter takes it over.
ADAPTER_SEATS = """CREATE TABLE IF NOT EXISTS adapter_seats (
    project TEXT NOT NULL, identity TEXT NOT NULL, session TEXT NOT NULL, role TEXT NOT NULL, host TEXT NOT NULL,
    machine TEXT NOT NULL, last_seen REAL NOT NULL, locked INTEGER NOT NULL,
    PRIMARY KEY (project, identity),
    FOREIGN KEY (project, identity) REFERENCES seats(project, identity) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED
)"""


def upgrade(db: sqlite3.Connection) -> None:
    """Check the layout inside the caller's write transaction, upgrading a 0.5.0 store in place, then the indexes.

    0.5.0 had no kind column, no reply_id column and no adapter_seats table; each of its messages was acknowledged
    step by step, as a handoff is now, none of its steps was taken by a reply, and each of its seats was joined from
    the CLI.
    """
    try:
        if _schema(db, previous=True):
            db.execute("ALTER TABLE messages ADD COLUMN kind TEXT NOT NULL DEFAULT 'handoff'")
            # The schema check lets reply_id be there already, as it lets adapter_seats be.
            if not db.execute("SELECT 1 FROM pragma_table_info('acknowledgments') WHERE name='reply_id'").fetchone():
                db.execute("ALTER TABLE acknowledgments ADD COLUMN reply_id TEXT")
            db.execute(ADAPTER_SEATS)
            # Their conditions now name withdrawn too; 0.5.0's would no longer match the queries that use them.
            db.execute("DROP INDEX IF EXISTS bridge_open")
            db.execute("DROP INDEX IF EXISTS bridge_retire")
            _schema(db)
    except ValueError as error:
        raise ProtocolError(str(error)) from None
    db.execute("""CREATE INDEX IF NOT EXISTS bridge_watch ON messages
        (project,recipient,created_at,message_id,expires_at) WHERE state='queued'""")
    db.execute(f"""CREATE INDEX IF NOT EXISTS bridge_open ON messages
        (project,recipient,created_at,message_id) WHERE state NOT IN {FINISHED_SQL}""")
    db.execute(f"""CREATE INDEX IF NOT EXISTS bridge_retire ON messages
        (updated_at,project,message_id) WHERE state IN {FINISHED_SQL} AND body != ''""")
    db.execute("""CREATE INDEX IF NOT EXISTS bridge_ack_message ON acknowledgments(project,message_id)""")


class Mailbox(ChannelStore):
    def __init__(self, root: Path, routes: dict[str, frozenset[str]], *, existing=False):
        self.root = Path(root)
        self.routes = routes
        # Private files, not a security boundary against the same OS account.
        os.umask(0o077)
        if existing:
            # A native listener verifies an already-held seat. Opening it must not upgrade or retire mail.
            self.db = sqlite3.connect((root / "mailbox.sqlite3").absolute().as_uri() + "?mode=rw", uri=True, timeout=5)
        else:
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.db = sqlite3.connect(root / "mailbox.sqlite3", timeout=30)
        try:
            if existing:
                _schema(self.db)
                return
            self.db.execute("PRAGMA foreign_keys = ON")
            self.db.execute("PRAGMA synchronous = FULL")
            self.db.execute("PRAGMA secure_delete = ON")
            # One transaction: an incompatible existing store is refused before anything is created.
            with self.transaction():
                self._create_and_check_schema()
            self.retention = self.retire_finished()
        except BaseException:
            self.db.close()  # a refused store leaves no connection behind for the caller to leak
            raise

    def _create_and_check_schema(self) -> None:
        self.db.execute("""CREATE TABLE IF NOT EXISTS messages (
            project TEXT NOT NULL, message_id TEXT NOT NULL,
            sender TEXT NOT NULL, recipient TEXT NOT NULL, reply_to TEXT,
            body TEXT NOT NULL, created_at REAL NOT NULL, expires_at REAL NOT NULL,
            state TEXT NOT NULL, updated_at REAL NOT NULL, kind TEXT NOT NULL DEFAULT 'handoff',
            PRIMARY KEY (project, message_id),
            FOREIGN KEY (project, reply_to) REFERENCES messages(project, message_id)
        )""")
        self.db.execute("""CREATE TABLE IF NOT EXISTS acknowledgments (
            event_id INTEGER PRIMARY KEY, project TEXT NOT NULL,
            message_id TEXT NOT NULL, agent TEXT NOT NULL, state TEXT NOT NULL,
            at REAL NOT NULL, reply_id TEXT,
            FOREIGN KEY (project, message_id) REFERENCES messages(project, message_id)
        )""")
        self.db.execute("""CREATE TABLE IF NOT EXISTS seats (
            project TEXT NOT NULL, identity TEXT NOT NULL, session TEXT NOT NULL, joined_at REAL NOT NULL,
            PRIMARY KEY (project, identity), UNIQUE (project, session)
        )""")
        self.db.execute(ADAPTER_SEATS)
        upgrade(self.db)

    def close(self) -> None:
        self.db.close()

    @contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def retire_finished(self, *, project: str | None = None) -> RetentionResult:
        """Drop content after 24h terminal age (completed, failed or withdrawn); retain tombstones and the ack history.

        Empty body is reserved for retirement: send never accepts an empty
        message. Keeping the row preserves foreign keys and prevents replay.
        Acknowledgments hold no body, so they stay as the record of who moved
        the message to which state and when; removed_acknowledgments is always 0
        and stays in the result for callers that read it.
        A never-claimed queued message is retired 24h after it expired (it can
        no longer be claimed); received/running work is never retired.
        A project limits the pass to that project; None covers the whole store.
        """
        # Unary + keeps the store-wide plans (bridge_retire's updated_at range), not a project scan.
        scope, scoped = ("AND +project = ?", (project,)) if project is not None else ("", ())
        with self.transaction():
            cutoff = time.time() - RETENTION_SECONDS
            targets = self.db.execute(
                f"""SELECT project, message_id FROM messages
                   WHERE state IN {FINISHED_SQL} AND body != ''
                   AND updated_at <= ? {scope}""",
                (cutoff, *scoped),
            ).fetchall() + self.db.execute(
                f"""SELECT project, message_id FROM messages
                   WHERE state = 'queued' AND body != '' AND expires_at <= ? {scope}""",
                (cutoff, *scoped),
            ).fetchall()
            for project, message_id in targets:
                self.db.execute(
                    "UPDATE messages SET body = '' WHERE project = ? AND message_id = ?",
                    (project, message_id),
                )
            return RetentionResult(len(targets), 0)

    def get(self, project: str, message_id: str) -> Message:
        validate_id(message_id)
        row = self.db.execute(
            f"SELECT {MESSAGE_COLUMNS} FROM messages WHERE project = ? AND message_id = ?",
            (project, message_id),
        ).fetchone()
        if row is None:
            raise ProtocolError("message not found")
        return Message(*row)

    def send(self, args: argparse.Namespace) -> tuple[Message, str]:
        """The stored message and its recipient's seat_holding, read in the same write transaction."""
        validate_route(self.routes, args.project, args.sender, args.recipient)
        agents = self.routes[args.project]
        if parse_seat(agents, args.sender)[1] != parse_seat(agents, args.recipient)[1]:
            raise ProtocolError("sender and recipient must be on the same channel, including replies")
        validate_id(args.id)
        # The one place the default lives: every client that omits a lifetime gets the maximum.
        ttl = 86400 if args.ttl is None else args.ttl
        positive_bound(ttl, 86400, "ttl")
        if not args.body.strip() or len(args.body.encode("utf-8")) > 65536:
            raise ProtocolError("body must contain text and be at most 65536 bytes")
        if args.sender == args.recipient:
            raise ProtocolError("sender and recipient must differ")
        if args.reply_to is not None:
            validate_id(args.reply_to)
        complete = getattr(args, "complete", False)  # Programmatic callers may leave it out.
        if complete and args.reply_to is None:
            raise ProtocolError("complete requires a reply-to message")
        # As for the lifetime, the one place the default lives: a send without a kind behaves as every send did.
        kind = getattr(args, "kind", None)
        kind = DEFAULT_KIND if kind is None else kind
        if kind not in KINDS:
            raise ProtocolError("kind must be note, request or handoff")
        with self.transaction():
            self.require_session(args.project, args.sender, args.session)
            row = self.db.execute(
                f"SELECT {MESSAGE_COLUMNS} FROM messages WHERE project = ? AND message_id = ?",
                (args.project, args.id),
            ).fetchone()
            if row is not None:
                existing = Message(*row)
                if not existing.body:
                    # A retry of the sender's own message (the body is gone, so all but the body must match) learns
                    # it landed and how it ended; anything else, new content under a reused ID included, only that
                    # the ID is taken.
                    retry = (existing.sender, existing.recipient, existing.reply_to, existing.expires_at,
                             existing.kind) == (args.sender, args.recipient, args.reply_to, existing.created_at + ttl,
                                                kind)
                    if retry and existing.state in RETIRED_OUTCOMES:
                        raise ProtocolError(f"message {RETIRED_OUTCOMES[existing.state]} and its body was retired "
                                            "after 24-hour retention; this id cannot be reused")
                    raise ProtocolError("message retired after retention; id cannot be reused")
                # The lifetime is part of the payload. The stored expiry is created_at + ttl computed once,
                # so the same ttl gives the same float again.
                if (existing.sender, existing.recipient, existing.reply_to, existing.body, existing.expires_at,
                        existing.kind) != (args.sender, args.recipient, args.reply_to, args.body,
                                           existing.created_at + ttl, kind):
                    raise ProtocolError("duplicate id has different payload")
                if complete:
                    self._complete(existing, time.time(), new=False)
                return existing, self.seat_holding(args.project, existing.recipient)
            if args.reply_to is not None:
                original = self.get(args.project, args.reply_to)
                if (args.sender, args.recipient) != (original.recipient, original.sender):
                    raise ProtocolError("reply must reverse original participants")
            now = time.time()
            message = Message(args.project, args.id, args.sender, args.recipient,
                              args.reply_to, args.body, now, now + ttl, "queued", now, kind)
            self.db.execute(f"INSERT INTO messages ({MESSAGE_COLUMNS}) VALUES ({MESSAGE_VALUES})",
                            tuple(asdict(message).values()))
            if complete:  # A refusal rolls the reply back with it: both happen, or neither.
                self._complete(message, now, new=True)
            return message, self.seat_holding(args.project, message.recipient)

    def inbox(self, project: str, agent: str) -> list[Message]:
        validate_route(self.routes, project, agent)
        # An empty body marks a retired tombstone, which is no longer actionable work.
        return [Message(*row) for row in self.db.execute(
            f"""SELECT {MESSAGE_COLUMNS} FROM messages WHERE project = ? AND recipient = ?
               AND state NOT IN {FINISHED_SQL} AND body != '' ORDER BY created_at, message_id""",
            (project, agent),
        )]

    def inbox_notices(self, project: str, agent: str) -> list[dict]:
        """The inbox, minus every body: safe to announce from a prompt hook."""
        now = time.time()
        return [{"id": m.message_id, "sender": m.sender, "state": m.state, "kind": m.kind,
                 "age_seconds": max(0, math.floor(now - m.created_at)), "expired": now >= m.expires_at}
                for m in self.inbox(project, agent)]

    def newest_arrival(self, project: str, agent: str) -> int:
        """Store-assigned rowid of the newest message ever addressed to the seat, 0 without one.

        Rows are never deleted (retirement only empties a body), so within one database this changes
        only when mail arrives, never when it finishes: "new mail" is judged by the store, never by
        sender-supplied text or times. A restored or re-created store starts again; callers pair this
        with the database file's identity.
        """
        validate_route(self.routes, project, agent)
        return self.db.execute(
            "SELECT COALESCE(MAX(rowid), 0) FROM messages WHERE project = ? AND recipient = ?",
            (project, agent),
        ).fetchone()[0]

    def notices(self, project: str, agent: str) -> list[Notice]:
        validate_route(self.routes, project, agent)
        return [Notice(*row) for row in self.db.execute(
            """SELECT project, message_id, recipient, kind FROM messages
               WHERE project = ? AND recipient = ? AND state = 'queued'
               AND expires_at > ? ORDER BY created_at, message_id""",
            (project, agent, time.time()),
        )]

    def show(self, project: str, agent: str, message_id: str) -> Message:
        validate_route(self.routes, project, agent)
        message = self.get(project, message_id)
        if agent not in (message.sender, message.recipient):
            raise ProtocolError("only participants may read a message")
        if not message.body:
            raise ProtocolError("message content retired after 24-hour retention")
        return message

    def ack(self, project: str, agent: str, message_id: str, state: str, session: str | None = None) -> Message:
        validate_route(self.routes, project, agent)
        with self.transaction():
            self.require_session(project, agent, session)
            return self._acknowledge(self.get(project, message_id), agent, state, time.time())

    def withdraw(self, project: str, agent: str, message_id: str, session: str | None = None) -> Message:
        """The sender takes back its own message before work on it starts; a repeat is harmless."""
        validate_route(self.routes, project, agent)
        with self.transaction():
            self.require_session(project, agent, session)
            message = self.get(project, message_id)
            if message.sender != agent:
                raise ProtocolError("only the sender may withdraw")
            if message.state == "withdrawn":  # Even once retired.
                return message
            if not message.body:
                raise ProtocolError("message retired after retention; cannot withdraw")
            if message.state not in WITHDRAWABLE:
                raise ProtocolError(f"cannot withdraw: the message is already {message.state}")
            # Withdrawn, the reply that completed a message would leave it completed without an answer.
            if message.reply_to is not None and self.db.execute(
                    """SELECT 1 FROM acknowledgments WHERE project = ? AND message_id = ? AND state = 'completed'
                       AND reply_id = ?""", (project, message.reply_to, message_id)).fetchone() is not None:
                raise ProtocolError("cannot withdraw: this reply completed the message it answers")
            now = time.time()
            self.db.execute(
                "UPDATE messages SET state = 'withdrawn', updated_at = ? WHERE project = ? AND message_id = ?",
                (now, project, message_id),
            )
            # The history records who withdrew it and when, as it records each acknowledgement.
            self.db.execute(
                "INSERT INTO acknowledgments(project, message_id, agent, state, at) VALUES (?, ?, ?, 'withdrawn', ?)",
                (project, message_id, agent, now),
            )
            return replace(message, state="withdrawn", updated_at=now)

    def _acknowledge(self, message: Message, agent: str, state: str, now: float, *,
                     reply: str | None = None) -> Message:
        """One step of the acknowledgement machine, inside the caller's write transaction; reply names the reply that
        answers the message and takes the step, which the history records."""
        if message.recipient != agent:
            raise ProtocolError("only recipient may acknowledge")
        if message.state == "withdrawn":
            raise ProtocolError("message was withdrawn by its sender; it cannot be acknowledged")
        if state == message.state:  # Repeating a state stays harmless, even once retired.
            return message
        if not message.body:
            raise ProtocolError("message retired after retention; cannot acknowledge")
        if state == "completed" and message.kind == "request" and reply is None:
            raise UnansweredRequest(message.message_id)
        allowed = TRANSITIONS[message.state]
        if message.kind == "note" and message.state in ("queued", "received"):
            allowed = allowed | {"completed"}  # A note asks nothing, so one acknowledgement may close it.
        if state not in allowed:
            raise ProtocolError(f"invalid transition {message.state} -> {state}")
        if now >= message.expires_at and state in ("received", "running"):
            raise ProtocolError("expired message cannot be claimed or started")
        self.db.execute(
            "UPDATE messages SET state = ?, updated_at = ? WHERE project = ? AND message_id = ?",
            (state, now, message.project, message.message_id),
        )
        self.db.execute(
            "INSERT INTO acknowledgments(project, message_id, agent, state, at, reply_id) VALUES (?, ?, ?, ?, ?, ?)",
            (message.project, message.message_id, agent, state, now, reply),
        )
        return replace(message, state=state, updated_at=now)

    def _complete(self, reply: Message, now: float, *, new: bool) -> None:
        """Step the message a reply answers to completed, as its recipient, inside the reply's transaction.

        The ack machine's rules, checked here first so that a retry's error can say its reply is stored: an open
        message only, and an expired one only if no step left is receiving or starting it, which an expired message
        cannot take. A note closes in one step, as ack allows; other kinds take every step. A new reply never completes
        a message twice; a retry of the reply that completed it is harmless. A withdrawn reply, never seen by its
        recipient, completes nothing, and a retry of it is refused even once the message is completed; the reply that
        completed a message, named in each step's history, cannot be withdrawn. This is how a request is completed.
        """
        original = self.get(reply.project, reply.reply_to)
        problem = None
        if original.state in ("failed", "withdrawn") or (new and original.state == "completed"):
            problem = f"it is already {original.state}"
        elif reply.state == "withdrawn":
            # A withdrawn reply never reaches its recipient, so it is never the answer that completes the message, not
            # even one another answer completed. Only an open message still takes an answer under a new id.
            hint = "" if original.state == "completed" else "; send the answer under a new id"
            raise ProtocolError(f"cannot complete the reply-to message: the reply under this id was withdrawn{hint}")
        else:
            steps = ("queued", "received", "running", "completed")
            path = ("completed",) if original.kind == "note" else steps[steps.index(original.state) + 1:]
            if now >= original.expires_at and {"received", "running"} & set(path):
                problem = "it expired before it was started"
        if problem is not None:
            # A retry's reply was stored by an earlier send: say so, or its sender may send it again under a new ID.
            stored = "" if new else "; the reply under this id was already stored and is unchanged"
            raise ProtocolError(f"cannot complete the reply-to message: {problem}{stored}")
        for state in path:
            original = self._acknowledge(original, reply.sender, state, now, reply=reply.message_id)


# What readable JSON leaves raw that line readers and terminals act on: DEL, the C1 controls (NEL among them)
# and the Unicode line and paragraph separators. Outside its strings JSON is ASCII, so escaping them changes no value.
RAW_BREAKS = re.compile("[\x7f-\x9f\u2028\u2029]")


def json_line(value, *, readable: bool) -> str:
    """One line of JSON that no line splitter or terminal can break; readable keeps other non-ASCII text as is.

    A peer body leaves the store only inside this: the CLI's output and the MCP huddle_read result.
    """
    return RAW_BREAKS.sub(lambda match: f"\\u{ord(match.group()):04x}", json.dumps(value, ensure_ascii=not readable))


def _output_line(value) -> str:
    # Output follows committed writes, so it must not fail on encoding: readable
    # UTF-8 only on a UTF-8 stream, lossless JSON escapes everywhere else.
    try:
        readable = codecs.lookup(getattr(sys.stdout, "encoding", None) or "ascii").name == "utf-8"
    except LookupError:
        readable = False
    return json_line(value, readable=readable)


def emit(value) -> None:
    print(_output_line(value), flush=True)


def _write_notice_pipe(fd: int, data: bytes) -> None:
    # A buffered pipe can first report a missing reader at flush, then retry at shutdown (exit 120).
    # Write directly so a refusal before the final newline leaves the request for a new listener.
    while data:
        count = os.write(fd, data)
        if not count:
            raise BrokenPipeError("the notice pipe stopped accepting output")
        data = data[count:]


def _watch_requests_only(mailbox: Mailbox, args: argparse.Namespace) -> int:
    thread = getattr(args, "codex_thread", None)
    session = args.session
    bound = getattr(args, "stop_with_parent", False)
    if bound and (thread is not None or not args.once):
        raise ProtocolError("--stop-with-parent requires --requests-only --once")
    if thread is None and not args.once:
        raise ProtocolError("--requests-only requires --once or --codex-thread")
    if thread is not None:
        if args.once:
            raise ProtocolError("--codex-thread and --once cannot be combined")
        try:
            valid = str(uuid.UUID(thread)) == thread
        except ValueError:
            valid = False
        if not valid:
            raise ProtocolError("--codex-thread requires a canonical lowercase thread UUID")
        if not session or parse_seat(roster(mailbox.routes, args.project), args.agent)[1] is None:
            raise ProtocolError("--codex-thread requires a held channel seat and its explicit --session")
    # Before the listener lease: a watch for a seat it does not hold must never read as armed.
    mailbox.require_session(args.project, args.agent, session)
    if args.seconds is not None:
        positive_bound(args.seconds, 1500, "seconds")
    deadline = None if args.seconds is None else time.monotonic() + args.seconds
    from .mail_events import MailChanges
    from .leases import ListenerLeaseCancelled
    from .wake import WakeCursor, next_request
    cursor = WakeCursor.for_seat(mailbox.root, args.project, args.agent, environ=os.environ)

    stopped = threading.Event()
    previous = None
    since = None
    admission_error = None
    owner_alive = None  # with --stop-with-parent: whether the starter is still running, checked at once

    def listening():
        return (not stopped.is_set() and not terminated and (owner_alive is None or owner_alive())
                and (thread is None or deadline is None or time.monotonic() < deadline))

    def eligible(after):
        mailbox.require_session(args.project, args.agent, session)
        return next_request(mailbox.db, args.project, args.agent, after, since=since)

    def select_request(after):
        nonlocal previous
        previous = after
        # Checked after the read: never reserve a request for a starter that is gone or a wait that has ended,
        # whether it went before the read or during it.
        with mailbox.transaction():
            found = eligible(after)
        return found if listening() else None

    def notify(message_id):
        nonlocal admission_error, provider_refused
        may_have_written = False
        # The cursor fsync can overlap a leave, withdrawal, or acknowledgement.
        # Serialize the one fixed output line with the seat's final eligibility check.
        try:
            with mailbox.transaction():
                # Checked after the re-read as well: a starter that exits during it gets no notice, and the
                # refusal restores the cursor for the next listener.
                if eligible(previous) != message_id or not listening():
                    return False
                if thread is None:
                    line = _output_line({"project": args.project, "recipient": args.agent, "kind": "request",
                                         "notice": f"agent-huddle: new request for {args.agent}; check inbox"})
                    out = sys.stdout
                    # Some desktop hosts use a socket pair for the child's stdout pipe.
                    mode = os.fstat(out.fileno()).st_mode if out is sys.__stdout__ else 0
                    if stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode):
                        _write_notice_pipe(out.fileno(), (line + os.linesep).encode(out.encoding or "utf-8"))
                        may_have_written = True
                    else:
                        # A forwarding stream can send the line and then fail inside write() itself.
                        may_have_written = True
                        try:
                            out.write(line + "\n")
                        except BrokenPipeError:
                            may_have_written = False
                            raise
                        out.flush()
                    return True
        except (ProtocolError, sqlite3.Error, OSError) as error:
            if may_have_written:  # Includes a failure ending the read transaction after dispatch.
                raise TimeoutError("the notice may have been written") from error
            admission_error = error
            return False  # A known refusal: restore the prior cursor before reporting an admission failure.
        from . import codex_wake
        if not listening():
            return False
        provider_refused = not codex_wake.notify(os.environ.get("AGENT_HUDDLE_CODEX_SOCKET"), thread)
        return not provider_refused

    # Set only when the Codex host refused a dispatch. A cursor lock held by another listener, or a request that
    # stopped being eligible before dispatch, never reached the host and does not earn its backoff.
    provider_refused = False
    previous_sigterm = None
    seen = False
    delay = 1
    changes = None
    terminated = []  # set only by the SIGTERM handler
    stopping = threading.Lock()  # _stop never touches a MailChanges after it has closed

    def _stop() -> None:  # the starter's exit, from the follower thread, or a starter found gone on entry
        with stopping:
            stopped.set()
            if changes is not None:
                changes.stop()

    def _on_sigterm(*_a) -> None:
        # Runs on the main thread between any two bytecodes, even inside a lock this thread holds (an Event's own,
        # say) or inside itself, so it takes no lock: a plain flag, then MailChanges.stop(), a non-blocking pipe
        # write or SetEvent that stays set. It is installed only while the mail watch is open.
        terminated.append(True)
        changes.stop()

    def _forget_changes() -> None:
        nonlocal changes
        with stopping:
            changes = None

    with ExitStack() as held:
        # A host-owned one-shot wait (--stop-with-parent) follows its starter before it takes anything, so a watch
        # whose starter has gone never reads as armed; it ends when that process exits.
        if bound:
            owner_alive = held.enter_context(parent_exit.stop_when_parent_exits(_stop))
            if not listening():
                return 3
        changes = held.enter_context(MailChanges(mailbox.root))
        held.callback(_forget_changes)  # unwinds first: a late stop() then leaves the closed MailChanges alone
        if thread:
            held.enter_context(cursor.codex_listener())
        if not listening():
            return 3
        try:  # the shared listener lease: wake.listener_status reads armed meanwhile; a stop ends the wait for it
            held.enter_context(cursor.armed(cancel=stopped))
        except ListenerLeaseCancelled:
            return 3
        if hasattr(signal, "SIGTERM") and threading.current_thread() is threading.main_thread():
            previous_sigterm = signal.getsignal(signal.SIGTERM)
            signal.signal(signal.SIGTERM, _on_sigterm)
        try:
            if thread is not None:
                with mailbox.transaction():
                    mailbox.require_session(args.project, args.agent, session)
                    since = cursor.enroll(mailbox.db, args.project, args.agent, session, thread)
                emit({"status": "listening", "project": args.project, "recipient": args.agent})
            while listening():
                provider_refused = False  # a lock miss returns False without calling notify
                delivered = cursor.deliver(select_request, notify)
                if admission_error is not None:
                    raise admission_error
                if delivered is True:
                    if thread is None:
                        return 0
                    seen = True
                remaining = None if deadline is None else deadline - time.monotonic()
                # Not only a stop: a starter seen gone with no exit event to call stop() must not leave a wait open.
                if not listening() or (remaining is not None and remaining <= 0):
                    break
                if delivered is True:
                    delay = 1
                    continue
                if provider_refused:
                    # Only a stop can interrupt backoff. Mail activity cannot advance or postpone the retry.
                    changes.wait_stop(delay if remaining is None else min(remaining, delay))
                    delay = min(60, delay * 2)
                    continue
                if delivered is None:
                    delay = 1  # A False that never reached the host neither advances nor resets the backoff.
                timeout = remaining
                if delivered is False:
                    timeout = 0.1 if remaining is None else min(0.1, remaining)
                if not changes.wait(timeout) and delivered is None:
                    break
            return 0 if seen else 3
        finally:
            if previous_sigterm is not None:
                signal.signal(signal.SIGTERM, previous_sigterm)


def watch(mailbox: Mailbox, args: argparse.Namespace) -> int:
    validate_route(mailbox.routes, args.project, args.agent)
    if getattr(args, "requests_only", False):
        return _watch_requests_only(mailbox, args)
    if getattr(args, "codex_thread", None) is not None:
        raise ProtocolError("--codex-thread requires --requests-only")
    if getattr(args, "session", None) is not None:
        raise ProtocolError("--session on watch requires --requests-only")
    if getattr(args, "stop_with_parent", False):
        raise ProtocolError("--stop-with-parent requires --requests-only --once")
    seconds = 1200 if args.seconds is None else args.seconds
    positive_bound(seconds, 1500, "seconds")
    deadline = time.monotonic() + seconds
    seen: set[str] = set()
    while True:
        for notice in mailbox.notices(args.project, args.agent):
            if notice.message_id not in seen:
                emit(asdict(notice))
                seen.add(notice.message_id)
                if args.once:
                    return 0
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return 0 if seen else 3
        time.sleep(min(0.25, remaining))


def read_bounded(stream, limit: int) -> bytes:
    """Read to end of input or limit bytes, waiting on a descriptor an ancestor left non-blocking."""
    chunks, size = [], 0
    while size < limit:
        try:
            chunk = stream.read(limit - size)
        except BlockingIOError:
            chunk = None
        if chunk is None:  # Nothing available yet: wait until it is readable or closed.
            select.select([stream], [], [])
            continue
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
    return b"".join(chunks)


def read_body(path: str) -> str:
    # One byte past the limit proves an oversized body without reading a stream to its end.
    if path == "-":
        if sys.stdin is None:  # Descriptor 0 was closed when this process started.
            raise ProtocolError("standard input is closed; pass a --body-file path instead of -")
        data = read_bounded(sys.stdin.buffer, 65537)
    else:
        with open(path, "rb") as handle:
            data = read_bounded(handle, 65537)
    if len(data) > 65536:
        raise ProtocolError("body must contain text and be at most 65536 bytes")
    try:
        return data.decode("utf-8")  # Verbatim: retries compare bodies exactly, trailing newline included.
    except UnicodeDecodeError:
        raise ProtocolError("body file must be valid UTF-8") from None


def configuration_routes(value: object) -> dict[str, frozenset[str]]:
    """Validate the entire allowlist before opening or modifying any mailbox."""
    if not isinstance(value, dict) or set(value) != {"version", "projects"}:
        raise ProtocolError("config must contain exactly version and projects")
    if type(value["version"]) is not int or value["version"] != 1:
        raise ProtocolError("unsupported config version; expected 1")
    projects = value["projects"]
    if not isinstance(projects, dict) or not projects:
        raise ProtocolError("config projects must be a nonempty object")
    routes = {}
    for project, agents in projects.items():
        if not isinstance(project, str) or not ID_PATTERN.fullmatch(project):
            raise ProtocolError("invalid config project name")
        if not isinstance(agents, list) or len(agents) < 2:
            raise ProtocolError("each config project requires at least two agents")
        if any(not isinstance(agent, str) or not ID_PATTERN.fullmatch(agent) for agent in agents):
            raise ProtocolError("invalid config agent name")
        if len(set(agents)) != len(agents):
            raise ProtocolError("duplicate config agent")
        routes[project] = frozenset(agents)
    return routes


def unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ProtocolError(f"duplicate config key: {key}")
        result[key] = value
    return result


def load_configuration(root: Path) -> dict[str, frozenset[str]]:
    path = root / "config.json"
    data = path.read_bytes()
    if nesting(data) > MAX_NESTING:
        raise ConfigurationUnreadable("invalid config JSON: nested too deeply")
    try:
        value = json.loads(data.decode("utf-8"), object_pairs_hook=unique_object)
    except ProtocolError as error:  # a duplicate key, from unique_object; before ValueError, its base
        raise ConfigurationUnreadable(str(error)) from error
    except ValueError as error:  # the decoder: malformed JSON, not UTF-8, an integer past the digit limit
        raise ConfigurationUnreadable(f"invalid config JSON: {error}") from error
    try:
        return configuration_routes(value)
    except ProtocolError as error:
        raise ConfigurationUnreadable(str(error)) from error


def create_configuration(root: Path, project: str, agents: list[str]) -> None:
    value = {"version": 1, "projects": {project: agents}}
    configuration_routes(value)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Exclusive creation never overwrites an existing installation's routing.
    fd = os.open(root / "config.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(value, indent=2) + "\n")


def setup_unfinished(report: dict) -> str:
    """Why a printed setup report is not ok, in one line built from its own fields."""
    if report["operation"] == "undo":
        if not report["result"]["receipt_found"]:
            return " ".join(report["result"]["notes"])  # Where it looked, and which variable may point elsewhere.
        return "undo kept configuration it could not safely change: " + ", ".join(report["result"]["kept"])
    if report["operation"] == "check":
        if not report["hosts"]:
            return "no host to check; name one with --host"
        problems = [f"{row['host']} {row['status']}" for row in report["hosts"] if row["status"] != "verified"]
        if report["shadows"] or report["unexamined"]:
            problems.append("a project configuration may override the user registration; see shadows and unexamined")
        return "not verified: " + "; ".join(problems)
    return "cannot register " + ", ".join(report["unconfigured"]) + "; see notes"


def parser() -> argparse.ArgumentParser:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--root", type=Path, default=None, help="mailbox directory (default: ~/.agent-huddle)")
    commands = cli.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init")
    init.add_argument("--project", help="project for a new configuration")
    init.add_argument("--agents", nargs="+", help="at least two allowed agents")
    send = commands.add_parser("send")
    send.add_argument("--project", required=True)
    send.add_argument("--sender", required=True)
    send.add_argument("--recipient", required=True)
    send.add_argument("--id", default=None)
    body = send.add_mutually_exclusive_group(required=True)
    body.add_argument("--body")
    body.add_argument("--body-file", help="read the body verbatim as UTF-8 from PATH, or '-' for standard input")
    send.add_argument("--session", help="holding session for a channel seat")
    send.add_argument("--reply-to")
    send.add_argument("--complete", action="store_true",
                      help="with --reply-to: also acknowledge that message completed, in the same transaction")
    send.add_argument("--kind", choices=KINDS,
                      help="to wake a listening peer for new work, use --kind request and omit --reply-to. "
                      "Answer a request with --reply-to and --complete. A note asks nothing. "
                      "A handoff (the default) tracks acknowledgements quietly.")
    send.add_argument("--ttl", type=float, help="seconds until the message expires (default and maximum: 86400)")
    for name in ("inbox", "show", "ack", "withdraw", "watch", "notices"):
        sub = commands.add_parser(name)
        sub.add_argument("--project", required=True)
        sub.add_argument("--agent", required=True)
        if name in ("show", "ack", "withdraw"):
            sub.add_argument("--id", required=True)
        if name in ("ack", "withdraw"):
            sub.add_argument("--session", help="holding session for a channel seat")
        if name == "ack":
            sub.add_argument("--state", choices=tuple(TRANSITIONS), required=True)
        if name == "watch":
            sub.add_argument("--seconds", type=float, default=None)
            sub.add_argument("--once", action="store_true")
            sub.add_argument("--requests-only", action="store_true",
                             help="listen for addressed top-level requests with --once or --codex-thread")
            sub.add_argument("--codex-thread", metavar="UUID",
                             help="continuously wake this exact Codex chat for requests arriving after first enrollment")
            sub.add_argument("--session", help="holding session for a channel seat (with --requests-only)")
            sub.add_argument("--stop-with-parent", action="store_true",
                             help="with --requests-only --once: stop when the process that started this one exits")
        if name == "notices":
            sub.add_argument("--text", action="store_true", help="one plain line for a prompt hook; nothing without mail")
            sub.add_argument("--cooldown", type=float, metavar="SECONDS",
                             help="with --text: repeat the line only for new mail or after SECONDS (at most 86400)")
    for name in ("join", "leave", "channels", "prompt"):
        sub = commands.add_parser(name)
        sub.add_argument("--project", required=True)
        sub.add_argument("--channel", required=(name != "channels"))
        sub.add_argument("--agent", required=name in ("join", "leave"), help="configured base agent name")
        if name in ("join", "leave"):
            sub.add_argument("--session", required=True)
        if name == "prompt":
            sub.add_argument("--out", type=Path, help="create CHANNEL.md in this directory; default: JSON only")
    seats = commands.add_parser("seats", help="inspect or release a local channel seat as the operator")
    release = seats.add_subparsers(dest="action", required=True).add_parser("release", help="preview a seat release")
    release.add_argument("--project", required=True)
    release.add_argument("--seat", required=True, help="full channel seat identity, for example codex-review")
    release.add_argument("--yes", action="store_true", help="release the named seat")
    from .netcli import add_commands
    add_commands(commands)
    for name in ("team-bind", "team-info", "team-join"):
        team = commands.add_parser(name)
        team.add_argument("--workspace", type=Path, default=Path.cwd(), help="project directory (default: current directory)")
        if name == "team-bind":
            team.add_argument("--project", required=True)
            team.add_argument("--default-channel")
            team.add_argument("--alias", action="append", default=[], metavar="PROVIDER=ROLE")
        elif name == "team-join":
            team.add_argument("--agent", help="your base agent or registered provider alias (or HUDDLE_AGENT)")
            team.add_argument("--channel", help="choose a specific assigned channel")
            team.add_argument("--path", type=Path, default=Path.cwd(),
                              help="where you are working, matched against the brief's channel paths (default: current directory)")
            team.add_argument("--exact", action="store_true",
                              help="--workspace itself must hold .agent-huddle/team.json; never use an enclosing or "
                              "main-checkout binding (the generated launcher passes this)")
            group = team.add_mutually_exclusive_group()
            group.add_argument("--session", help="stable chat ID (or HUDDLE_SESSION)")
            group.add_argument("--new-session", action="store_true", help="first join for a chat without a stable host ID; keep returned ID")
    commands.add_parser("doctor", help="inspect the existing store without modifying it")
    commands.add_parser("backup", help="snapshot and validate the existing store").add_argument("--out", required=True, type=Path)
    commands.add_parser("capabilities", help="describe supported commands without opening a store")
    hosts = commands.add_parser("hosts", help="plan, install or uninstall the user-level skill for agent hosts; opens no store")
    hosts.add_argument("action", nargs="?", choices=("plan", "install", "uninstall"), default="plan")
    hosts.add_argument("--host", action="append", metavar="NAME", help="only this host; repeat for several (default: every known host)")
    hosts.add_argument("--yes", action="store_true", help="carry out install or uninstall after reviewing its plan")
    setup = commands.add_parser("setup", help="preview, apply, undo or check the user-level MCP registration for agent "
                                "hosts; opens no store")
    setup.add_argument("--host", action="append", metavar="NAME", help="only this host; repeat for several (default: every detected host)")
    setup.add_argument("--yes", action="store_true", help="carry out the setup or undo after reviewing its preview")
    setup.add_argument("--undo", action="store_true", help="reverse what setup recorded in its receipt")
    setup.add_argument("--check", action="store_true", help="read only: call one read-only tool through each registration")
    setup.add_argument("--no-allow", action="store_true", help="register without Gemini CLI's automatic approval (trust)")
    setup.add_argument("--wake-on-request", action=argparse.BooleanOptionalAction,
                       help="enable or disable request-triggered turns for the named Claude Code or Codex hosts")
    from .hosts import HOSTS
    mcp = commands.add_parser("mcp", help="serve the huddle tools to one host's chats over stdio; the host starts it")
    mcp.add_argument("--host", required=True, choices=tuple(HOSTS), help="the host that starts this adapter")
    wake = mcp.add_mutually_exclusive_group()
    wake.add_argument("--wake", action="store_true", help="Claude Code alias for --wake-on-request")
    wake.add_argument("--wake-on-request", action="store_true", help="wake the joined chat for a new top-level request")
    mcp.add_argument("--workspace", metavar="PATH",
                     help="the host's workspace folder; used only when the host expanded it")
    cli.set_defaults(command_names=tuple(sorted(commands.choices)))
    return cli


def main() -> int:
    args = parser().parse_args()
    if args.command in ("remote", "serve"):
        from .netcli import run
        return run(args)
    if args.command in {"team-info", "team-join"}:
        if args.root is not None:
            raise ProtocolError("team discovery selects the bound root; omit --root")
        if args.command == "team-info":
            from .discovery import discover
            from .foundation import team_foundation
            registration = discover(args.workspace, store=False)  # it only looks: a store not made yet is no error
            emit({**registration, "foundation": team_foundation(registration)})
            return 0
        from .foundation import NOTICE
        from .team import ChannelChoice, team_join
        host_thread = os.environ.get("CODEX_THREAD_ID")
        agent = args.agent or os.environ.get("HUDDLE_AGENT") or ("codex" if host_thread else None)
        if not agent:
            raise ProtocolError("pass your provider name with --agent, or set HUDDLE_AGENT in your host")
        session = (str(uuid.uuid4()) if args.new_session else args.session or os.environ.get("HUDDLE_SESSION")
                   or (host_thread if agent == "codex" else None))
        if not session:
            raise ProtocolError("pass a stable chat ID with --session, or use --new-session on this chat's first join")
        try:
            result = team_join(args.workspace, agent, session, args.channel, path=args.path, exact=args.exact)
        except ChannelChoice as stop:  # entrypoint's one error line, with the listing as rows instead of escaped text
            print(json.dumps({"error": stop.problem, "notice": NOTICE, "candidates": stop.candidates}), file=sys.stderr)
            return 2
        # Provide usable argv even for the installation-free source launcher.
        launcher = Path(sys.argv[0]).resolve()
        prefix = ([sys.executable, "-I", str(launcher)] if launcher.name == "huddle.py" else
                  [sys.executable, "-I", "-m", "agent_huddle"]) + ["--root", result["root"]]
        from . import wake
        result["listener"] = wake.listener_status(Path(result["root"]), result["project"], result["identity"],
                                                  environ=os.environ)
        result["session"] = session
        result["command_prefix"] = prefix
        route = ["--project", result["project"], "--agent", result["identity"]]
        result["inbox_command"] = prefix + ["inbox", *route]
        result["watch_request_command"] = prefix + ["watch", *route, "--session", session, "--requests-only", "--once",
                                                  "--stop-with-parent"]
        emit(result)
        return 0
    if args.command == "team-bind":
        from .discovery import bind
        if args.root is None:
            raise ProtocolError("binding requires an explicit --root")
        aliases = {}
        for option in args.alias:
            key, sep, value = option.partition("=")
            if not sep or not key or not value or "=" in value or key in aliases:
                raise ProtocolError("each --alias must be a distinct PROVIDER=ROLE")
            aliases[key] = value
        emit(bind(args.workspace, args.root, args.project, args.default_channel, aliases))
        return 0
    if args.command == "mcp":  # Each chat's mailbox comes from its workspace binding, never from --root.
        if args.root is not None:
            raise ProtocolError("the adapter finds each chat's mailbox from its workspace binding; omit --root")
        from .adapter import main as serve_adapter
        return serve_adapter(args.host, args.workspace, wake=args.wake, wake_on_request=args.wake_on_request)
    if args.command == "hosts":  # Host skill directories only: no mailbox root is resolved, read or created.
        from .hosts import run
        result, unfinished = run(Path.home(), args.action, args.host, args.yes)
        emit(result)
        if unfinished:
            raise ProtocolError(unfinished)
        return 0
    if args.command == "setup":  # User-level host configuration only: no mailbox root is resolved, read or created.
        from .hostconfig import setup
        report = setup(Path.home(), Path.cwd(), args.host, yes=args.yes, undo=args.undo, check=args.check,
                       allow=not args.no_allow, wake_on_request=args.wake_on_request)
        emit(report)
        if not report["ok"]:
            raise ProtocolError(setup_unfinished(report))
        return 0
    # os.path.realpath, as Path.resolve() is from Python 3.13: until then resolve() raised RuntimeError for a symlink
    # loop, which escaped the one-line JSON error. A loop now fails at first use with an OSError on every version.
    args.root = Path(os.path.realpath((args.root if args.root is not None else Path.home() / ".agent-huddle").expanduser()))
    if args.command == "capabilities":
        from . import __version__
        from .netapi import TRANSPORT_OWNERSHIP, V1_OPERATIONS
        emit({"package_version": __version__, "protocol_version": 1, "commands": args.command_names,
              "channel_session_required_for": ["send", "ack", "withdraw"], "transport": "local-sqlite",
              # Any process of the same OS account can read the store, so a session is a label, not a secret.
              "seat_ownership": TRANSPORT_OWNERSHIP["local-sqlite"], "transports": list(TRANSPORT_OWNERSHIP),
              "seat_ownership_by_transport": TRANSPORT_OWNERSHIP,
              "network_service": True, "network_operations": V1_OPERATIONS,
              "optional_interfaces": {"mcp": {"extra": "mcp", "command": "agent-huddle-mcp",
                                              "transports": ["stdio", "streamable-http-loopback"]},
                                      # The adapter a host starts for its chats: the standard library serves it.
                                      "mcp_adapter": {"extra": None, "command": "agent-huddle mcp",
                                                      "transports": ["stdio"]}},
              "executes_messages": False, "background_wake_verified": False})
        return 0
    if args.command == "seats":
        from .leases import release_seat
        emit(release_seat(args.root, args.project, args.seat, yes=args.yes))
        return 0
    if args.command == "doctor":
        from .diagnostics import doctor
        emit(doctor(args.root))
        return 0
    if args.command == "backup":
        from .snapshot import backup
        emit(backup(args.root, args.out))
        return 0
    if args.command == "init" and (args.project is not None or args.agents is not None):
        if args.project is None or args.agents is None:
            raise ProtocolError("init requires both --project and --agents")
        create_configuration(args.root, args.project, args.agents)
    routes = load_configuration(args.root)
    if args.command == "prompt":
        emit(prompt(args.root, args.project, roster(routes, args.project), args.channel, args.agent, args.out))
        return 0
    # An unreadable, oversized or non-UTF-8 body never opens the mailbox; send itself rejects a blank one.
    if args.command == "send" and args.body_file is not None:
        args.body = read_body(args.body_file)
    if args.command == "notices" and args.cooldown is not None:
        if not args.text:
            raise ProtocolError("--cooldown requires --text")
        positive_bound(args.cooldown, 86400, "cooldown")
        from .notice_state import state_file
        args.state = state_file(args.root, args.project, args.agent)
    mailbox = Mailbox(args.root, routes, existing=args.command == "watch" and args.codex_thread is not None)
    try:
        if args.command == "init":
            emit({"ready": True, "root": str(args.root), "protocol_version": 1,
                  "retention": asdict(mailbox.retention)})
        elif args.command == "send":
            from . import wake
            if args.id is None:  # An explicit empty --id is a validation error, not a fresh id.
                args.id = str(uuid.uuid4())
            message, seat = mailbox.send(args)
            listener = wake.seat_listener_status(mailbox.db, args.root, args.project, message.recipient,
                                                 environ=os.environ)
            emit({**message.payload(), "recipient_seat": seat, "recipient_listener": listener})
        elif args.command in ("join", "leave"):
            emit(mailbox.membership(args.project, args.agent, args.channel, args.session, leave=args.command == "leave"))
        elif args.command == "channels":
            from . import wake
            skipped = []
            # Read occupancy and remote ownership from one snapshot, then release it before probing locks.
            mailbox.db.execute("BEGIN")
            try:
                rows = mailbox.channels(args.project, args.agent, args.channel, skipped=skipped)
                try:
                    remote_held = wake.remote_held_seats(mailbox.db, args.project)
                except sqlite3.Error:
                    remote_held = None
            finally:
                mailbox.db.rollback()
            for name in skipped:
                print(json.dumps({"warning": f"skipped channel {name}: a seat collides with a configured base agent"}),
                      file=sys.stderr)
            for row in rows:
                if remote_held is None or row["identity"] in remote_held:
                    row["listener"] = "unknown"
                else:
                    row["listener"] = wake.listener_status(args.root, args.project, row["identity"],
                                                           environ=os.environ)
            emit(rows)
        elif args.command == "inbox":
            emit([message.payload() for message in mailbox.inbox(args.project, args.agent)])
        elif args.command == "notices":
            from .notice_state import due, record, turn
            # Marker first: a message arriving before the listing is counted now and announced again next time.
            marker = None
            if args.cooldown is not None:  # The file's identity too: a store restored at the same path is new.
                store = os.stat(args.root / "mailbox.sqlite3")
                marker = [store.st_dev, store.st_ino, mailbox.newest_arrival(args.project, args.agent)]
            notices = mailbox.inbox_notices(args.project, args.agent)
            if not args.text:
                emit({"project": args.project, "agent": args.agent, "count": len(notices), "notices": notices})
            elif notices:
                # Check, print and record in one turn per seat, so an overlapping hook reads this one's record.
                # Not given the turn in time: another hook is announcing for this seat, so say nothing. Where no
                # lock can be had at all (a read-only state, no locks on its file system), due() decides alone.
                with (nullcontext(True) if marker is None else turn(args.state)) as mine:
                    now = time.time()  # after any wait: an earlier time would read the record as a clock gone back
                    if mine and (marker is None or due(args.state, marker, args.cooldown, now)):
                        # Only our own words and validated identifiers: no sender-supplied text.
                        counts = Counter(notice["state"] for notice in notices)
                        states = ", ".join(f"{counts[state]} {state}" for state in TRANSITIONS if counts[state])
                        one = len(notices) == 1
                        print(f"agent-huddle: {len(notices)} open message{'' if one else 's'} for {args.agent}"
                              f" ({states}); read {'it' if one else 'them'} with the inbox command", flush=True)
                        if marker is not None:  # After printing: if remembering fails, the line was still said.
                            record(args.state, marker, now)
        elif args.command == "show":
            emit(mailbox.show(args.project, args.agent, args.id).payload())
        elif args.command == "ack":
            emit(mailbox.ack(args.project, args.agent, args.id, args.state, args.session).payload())
        elif args.command == "withdraw":
            emit(mailbox.withdraw(args.project, args.agent, args.id, args.session).payload())
        elif args.command == "watch":
            return watch(mailbox, args)
        return 0
    finally:
        mailbox.close()


def entrypoint() -> int:
    """Shared error handling for the console script and module entry point."""
    try:
        return main()
    except (ValueError, sqlite3.Error, OSError) as error:
        print(json.dumps({"error": str(error)}), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print(json.dumps({"error": "interrupted"}), file=sys.stderr)
        return 130
