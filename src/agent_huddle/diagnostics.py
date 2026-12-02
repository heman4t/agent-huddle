"""Diagnostics that never open a Mailbox, initialize a database or run retention."""
from __future__ import annotations

from contextlib import closing
import os
from pathlib import Path
import sqlite3

_SIDECARS = ("mailbox.sqlite3-shm", "mailbox.sqlite3-wal")

# Positional reads/inserts in protocol 1 depend on column order as well as names.
_FIELDS = {
    "messages": (
        ("project", "TEXT"), ("message_id", "TEXT"), ("sender", "TEXT"),
        ("recipient", "TEXT"), ("reply_to", "TEXT"), ("body", "TEXT"),
        ("created_at", "REAL"), ("expires_at", "REAL"), ("state", "TEXT"),
        ("updated_at", "REAL"), ("kind", "TEXT"),
    ),
    # reply_id: the reply that took the step (send --reply-to --complete), else NULL.
    "acknowledgments": (
        ("event_id", "INTEGER"), ("project", "TEXT"), ("message_id", "TEXT"),
        ("agent", "TEXT"), ("state", "TEXT"), ("at", "REAL"), ("reply_id", "TEXT"),
    ),
    "seats": (("project", "TEXT"), ("identity", "TEXT"), ("session", "TEXT"), ("joined_at", "REAL")),
    # Which adapter chat holds a seat (cli.ADAPTER_SEATS); a seat without a row here was joined from the CLI.
    "adapter_seats": (
        ("project", "TEXT"), ("identity", "TEXT"), ("session", "TEXT"), ("role", "TEXT"), ("host", "TEXT"),
        ("machine", "TEXT"), ("last_seen", "REAL"), ("locked", "INTEGER"),
    ),
}

_PRIMARY_KEYS = {
    "messages": ("project", "message_id"),
    "acknowledgments": ("event_id",),
    "seats": ("project", "identity"),
    "adapter_seats": ("project", "identity"),
}

# The tables of 0.3.0 to 0.5.0 that this release changed: messages without kind, acknowledgments without reply_id.
# The first write by this release adds the columns (cli.upgrade); since a 0.5.0 check requires its exact column
# lists, 0.5.0 then refuses the store instead of misreading it.
_PREVIOUS = {"messages": _FIELDS["messages"][:-1], "acknowledgments": _FIELDS["acknowledgments"][:-1]}
# The columns that may be NULL: a message's reply link and a step's reply.
_NULLABLE = frozenset(("reply_to", "reply_id"))
# The table the same upgrade adds: only a store whose messages still lack kind may be without it, or without reply_id.
_ADDED = "adapter_seats"


def _schema(db: sqlite3.Connection, *, previous: bool = False) -> bool:
    """Raise unless the tables have this release's layout; with previous, a 0.5.0 store passes too.

    Returns whether the store still has the 0.5.0 layout.
    """
    earlier = absent = False
    for table, fields in _FIELDS.items():
        if db.execute("SELECT type FROM sqlite_master WHERE name=?", (table,)).fetchone() != ("table",):
            if table == _ADDED and earlier:
                absent = True
                continue
            raise ValueError(f"incompatible mailbox schema: missing table {table}")
        columns = db.execute(
            'SELECT name, type, pk, "notnull" FROM pragma_table_info(?) ORDER BY cid', (table,)
        ).fetchall()
        keys = tuple(name for name, _, position, _ in sorted(columns, key=lambda col: col[2]) if position)
        layout = tuple((name, typ.upper()) for name, typ, _, _ in columns)
        # Messages come first, so earlier says by now whether they have the 0.5.0 layout.
        older = layout != fields and layout == _PREVIOUS.get(table) and (table == "messages" or earlier)
        if ((layout != fields and not older) or
                keys != _PRIMARY_KEYS[table] or
                any(not required for name, _, _, required in columns if name not in _NULLABLE | {"event_id"}) or
                any(required for name, _, _, required in columns if name in _NULLABLE)):
            raise ValueError(f"incompatible mailbox schema: columns or primary key of {table}")
        earlier = earlier or older
    for table, referenced in (("messages", "reply_to"), ("acknowledgments", "message_id")):
        grouped = {}
        for group, target, child, parent in db.execute(
                'SELECT id, "table", "from", "to" FROM pragma_foreign_key_list(?) ORDER BY id, seq', (table,)):
            grouped.setdefault(group, []).append((target, child, parent))
        if [("messages", "project", "project"), ("messages", referenced, "message_id")] not in grouped.values():
            raise ValueError(f"incompatible mailbox schema: {table} has no composite message reference")
    if not absent:  # the record goes when its seat row does, however the seat is left
        grouped = {}
        for group, target, child, parent, deleted in db.execute(
                'SELECT id, "table", "from", "to", on_delete FROM pragma_foreign_key_list(?) ORDER BY id, seq',
                (_ADDED,)):
            grouped.setdefault(group, []).append((target, child, parent, deleted))
        if [("seats", "project", "project", "CASCADE"), ("seats", "identity", "identity", "CASCADE")] not in \
                grouped.values():
            raise ValueError(f"incompatible mailbox schema: {_ADDED} has no seat reference")
    for (index,) in db.execute(
            'SELECT name FROM pragma_index_list(?) WHERE "unique"=1 AND partial=0', ("seats",)):
        keys = tuple(row[0] for row in db.execute("SELECT name FROM pragma_index_info(?) ORDER BY seqno", (index,)))
        if keys == ("project", "session"):
            break
    else:
        raise ValueError("incompatible mailbox schema: seats lacks unique (project, session)")
    if earlier and not previous:
        raise ValueError("mailbox has the 0.5.0 layout; any command that writes it, such as init, upgrades it")
    return earlier


def _sidecars(root: Path) -> set[str]:
    """WAL sidecar files present now. SQLite creates them for a WAL store even on a read-only open."""
    present = {name for name in _SIDECARS if (root / name).exists()}
    with (root / "mailbox.sqlite3").open("rb") as stream:
        wal = stream.read(20)[18:20] == b"\x02\x02"  # page-1 file format write/read versions; 2 is WAL
    if wal and len(present) < len(_SIDECARS) and not os.access(root, os.W_OK):
        raise ValueError("mailbox is in WAL mode: SQLite must create its mailbox.sqlite3-wal and "
                         "mailbox.sqlite3-shm sidecar files beside the database even for a read-only "
                         "check, but the directory is not writable")
    return present


def doctor(root: Path) -> dict:
    """Check config, protocol structure and SQLite consistency; do not test peer liveness.

    The connection is read-only, but on a WAL-mode store SQLite itself creates any missing
    -wal/-shm sidecar files; the receipt names those that appeared during the check.
    """
    from .cli import load_configuration

    root = Path(os.path.realpath(root.expanduser()))  # not Path.resolve(): a loop raised RuntimeError before 3.13
    routes = load_configuration(root)
    path = root / "mailbox.sqlite3"
    if not path.is_file():
        raise ValueError("mailbox database missing; initialize explicitly")
    sidecars = _sidecars(root)
    # URI encoding is significant: '#', '?' and '%' are legal path characters.
    # Do not use immutable=1: other agents can legitimately write while this runs.
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        _schema(db, previous=True)  # a 0.5.0 store is sound as it is; the next write upgrades it
        if db.execute("PRAGMA quick_check(1)").fetchall() != [("ok",)]:
            raise ValueError("mailbox failed SQLite quick_check")
        if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise ValueError("mailbox has foreign key violations")
        journal_mode = db.execute("PRAGMA journal_mode").fetchone()[0]
    return {
        "ready": True, "read_only": True, "project_count": len(routes),
        "sqlite_version": sqlite3.sqlite_version, "journal_mode": journal_mode,
        "sidecars_created": sorted(_sidecars(root) - sidecars),
        "checks": {"configuration": "ok", "channel_schema": "ok",
                   "quick_check": "ok", "foreign_key_check": "ok"},
    }
