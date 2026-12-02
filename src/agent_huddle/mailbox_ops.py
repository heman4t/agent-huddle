"""Mailbox operations for one joined seat, shared by the env-bound MCP server and the stdlib adapter.

Neither the MCP SDK nor either server is imported here. `bound` is any object with root, project, role, channel,
identity and session: the seat a chat holds and the session that proves it.
"""
from __future__ import annotations

from contextlib import closing, contextmanager, nullcontext
import sqlite3

from .channels import ProtocolError, channel_seats, roster
from .cli import Mailbox, load_configuration, upgrade
from .diagnostics import _schema

# Protocol errors that tell a missing ID apart from another seat's message. At this boundary
# both answer alike, so tool calls cannot probe which IDs exist on other channels.
_UNAVAILABLE = frozenset(("message not found", "only recipient may acknowledge", "only the sender may withdraw",
                          "reply must reverse original participants"))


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
def _mail(bound, *, read_only, leaving=False):
    if bound.identity is None:
        raise ProtocolError("this server has not joined its assigned seat; call huddle_join")
    routes = load_configuration(bound.root)
    agents = roster(routes, bound.project)
    # Leave deletes only the exact held row (as the CLI leave), so a roster edit cannot trap it.
    if not leaving and channel_seats(agents, bound.channel).get(bound.role) != bound.identity:
        raise ProtocolError("the bound seat is no longer in the configured roster")
    uri = (bound.root / "mailbox.sqlite3").as_uri() + ("?mode=ro" if read_only else "?mode=rw")
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db:
        box = _ExistingMailbox(db, routes)
        if read_only:
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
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
