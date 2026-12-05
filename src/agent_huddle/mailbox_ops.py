"""Mailbox operations for one joined seat, shared by the env-bound MCP server and the stdlib adapter.

Neither the MCP SDK nor either server is imported here. `bound` is any object with root, project, role, channel,
identity and session: the seat a chat holds and the session that proves it.
"""
from __future__ import annotations

from contextlib import closing, contextmanager, nullcontext
import sqlite3
import time

from .channels import ProtocolError, channel_seats, roster
from .cli import (FINISHED, FINISHED_SQL, REQUEST_HINT, RETENTION_SECONDS, Mailbox, UnansweredRequest, json_line,
                  load_configuration, upgrade)
from .diagnostics import _schema

# Protocol errors that tell a missing ID apart from another seat's message. At this boundary
# both answer alike, so tool calls cannot probe which IDs exist on other channels.
_UNAVAILABLE = frozenset(("message not found", "only recipient may acknowledge", "only the sender may withdraw",
                          "reply must reverse original participants"))
# What a listing shows of each message: never its body, which huddle_read returns.
LISTED = ("message_id", "sender", "state", "kind", "created_at", "expires_at")


# How a chat that uses the tools answers a request, in REQUEST_HINT's terms; the CLI's words are in UnansweredRequest.
TOOL_ANSWER = "huddle_send with reply_to={id} and complete=true"
TOOL_FAIL = "huddle_ack failed"


def tool_text(error: ValueError) -> str:
    """What a tool says for a refused call: a missing ID and another seat's message alike, and a hint in tool terms."""
    if isinstance(error, UnansweredRequest):
        return REQUEST_HINT.format(id=error.message_id, reply=TOOL_ANSWER.format(id=error.message_id), fail=TOOL_FAIL)
    return "message unavailable" if str(error) in _UNAVAILABLE else str(error)


def inbox_page(box, project: str, identity: str, limit: int, offset: int) -> dict:
    """One page of the seat's unfinished mail, as the CLI's inbox counts it."""
    rows = box.db.execute(f"""SELECT {",".join(LISTED)} FROM messages
        WHERE project=? AND recipient=? AND state NOT IN {FINISHED_SQL} AND body!=''
        ORDER BY created_at,message_id LIMIT ? OFFSET ?""", (project, identity, limit + 1, offset)).fetchall()
    return {"messages": [dict(zip(LISTED, row)) for row in rows[:limit]], "has_more": len(rows) > limit}


def recipient_message(box, project: str, identity: str, message_id: str):
    """The seat's addressed message, applying the same retention window as the CLI."""
    message = box.get(project, message_id)
    if message.recipient != identity or not message.body or (
            message.state in FINISHED and time.time() - message.updated_at >= RETENTION_SECONDS):
        raise ProtocolError("message unavailable")
    return message


def read_line(box, project: str, identity: str, message_id: str) -> str:
    """Render one visible message as a single CLI line."""
    return json_line(recipient_message(box, project, identity, message_id).payload(), readable=True)


class _ExistingMailbox(Mailbox):
    """Reuse protocol operations without bootstrapping the store."""
    def __init__(self, db, routes):
        self.db, self.routes = db, routes

    def transaction(self):
        # Retention and the protocol operation share the one write transaction opened by _mail.
        if not self.db.in_transaction:
            raise RuntimeError("adapter writes must hold the write transaction")
        return nullcontext()


@contextmanager
def _mail(bound, *, read_only, leaving=False, settled=False):
    if bound.identity is None:
        raise ProtocolError("this server has not joined its assigned seat; call huddle_join")
    routes = load_configuration(bound.root)
    agents = roster(routes, bound.project)
    # Leave deletes only the exact held row (as the CLI leave), so a roster edit cannot trap it.
    if not leaving and channel_seats(agents, bound.channel).get(bound.role) != bound.identity:
        raise ProtocolError("the bound seat is no longer in the configured roster")
    uri = (bound.root / "mailbox.sqlite3").as_uri() + ("?mode=ro" if read_only and not settled else "?mode=rw")
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db:
        box = _ExistingMailbox(db, routes)
        if read_only:
            # Filesystem notifications can precede publication of a WAL commit. Wait for any writer
            # to finish before taking the observation snapshot, then prohibit mutations as usual.
            db.execute("BEGIN IMMEDIATE" if settled else "BEGIN")
            db.execute("PRAGMA query_only=ON")
            # Same read snapshot for checking layout, current holder and retrieving its messages.
            _schema(db)
            box.require_session(bound.project, bound.identity, bound.session)
            yield box
        else:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("PRAGMA secure_delete=ON")  # as the CLI: retired bodies must not linger in free pages
            # The CLI's 24-hour retention pass, limited to the bound project, then the protocol
            # operation, which checks the current holder inside this write transaction.
            with db:
                db.execute("BEGIN IMMEDIATE")
                upgrade(db)  # as the CLI: a 0.5.0 store is upgraded, an incompatible one refused before any write
                box.retire_finished(project=bound.project)
                yield box
