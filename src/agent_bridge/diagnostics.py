"""Diagnostics that never open a Mailbox, initialize a database or run retention."""
from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3

# Positional reads/inserts in protocol 1 depend on column order as well as names.
_FIELDS = {
    "messages": (
        ("project", "TEXT"), ("message_id", "TEXT"), ("sender", "TEXT"),
        ("recipient", "TEXT"), ("reply_to", "TEXT"), ("body", "TEXT"),
        ("created_at", "REAL"), ("expires_at", "REAL"), ("state", "TEXT"),
        ("updated_at", "REAL"),
    ),
    "acknowledgments": (
        ("event_id", "INTEGER"), ("project", "TEXT"), ("message_id", "TEXT"),
        ("agent", "TEXT"), ("state", "TEXT"), ("at", "REAL"),
    ),
    "seats": (("project", "TEXT"), ("identity", "TEXT"), ("session", "TEXT"), ("joined_at", "REAL")),
}

_PRIMARY_KEYS = {
    "messages": ("project", "message_id"),
    "acknowledgments": ("event_id",),
    "seats": ("project", "identity"),
}


def _schema(db: sqlite3.Connection) -> None:
    for table, fields in _FIELDS.items():
        if db.execute("SELECT type FROM sqlite_master WHERE name=?", (table,)).fetchone() != ("table",):
            raise ValueError(f"incompatible mailbox schema: missing table {table}")
        columns = db.execute(
            'SELECT name, type, pk, "notnull" FROM pragma_table_info(?) ORDER BY cid', (table,)
        ).fetchall()
        keys = tuple(name for name, _, position, _ in sorted(columns, key=lambda col: col[2]) if position)
        if (tuple((name, typ.upper()) for name, typ, _, _ in columns) != fields or
                keys != _PRIMARY_KEYS[table] or
                any(not required for name, _, _, required in columns if name not in {"reply_to", "event_id"}) or
                any(required for name, _, _, required in columns if name == "reply_to")):
            raise ValueError(f"incompatible mailbox schema: columns or primary key of {table}")
    for table, referenced in (("messages", "reply_to"), ("acknowledgments", "message_id")):
        grouped = {}
        for group, target, child, parent in db.execute(
                'SELECT id, "table", "from", "to" FROM pragma_foreign_key_list(?) ORDER BY id, seq', (table,)):
            grouped.setdefault(group, []).append((target, child, parent))
        if [("messages", "project", "project"), ("messages", referenced, "message_id")] not in grouped.values():
            raise ValueError(f"incompatible mailbox schema: {table} has no composite message reference")
    for (index,) in db.execute(
            'SELECT name FROM pragma_index_list(?) WHERE "unique"=1 AND partial=0', ("seats",)):
        keys = tuple(row[0] for row in db.execute("SELECT name FROM pragma_index_info(?) ORDER BY seqno", (index,)))
        if keys == ("project", "session"):
            break
    else:
        raise ValueError("incompatible mailbox schema: seats lacks unique (project, session)")


def doctor(root: Path) -> dict:
    """Check config, protocol structure and SQLite consistency; do not test peer liveness."""
    from .cli import load_configuration

    root = root.expanduser().resolve()
    routes = load_configuration(root)
    path = root / "mailbox.sqlite3"
    if not path.is_file():
        raise ValueError("mailbox database missing; initialize explicitly")
    # URI encoding is significant: '#', '?' and '%' are legal path characters.
    # Do not use immutable=1: other agents can legitimately write while this runs.
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        _schema(db)
        if db.execute("PRAGMA quick_check(1)").fetchall() != [("ok",)]:
            raise ValueError("mailbox failed SQLite quick_check")
        if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise ValueError("mailbox has foreign key violations")
        journal_mode = db.execute("PRAGMA journal_mode").fetchone()[0]
    return {
        "ready": True, "read_only": True, "project_count": len(routes),
        "sqlite_version": sqlite3.sqlite_version, "journal_mode": journal_mode,
        "checks": {"configuration": "ok", "channel_schema": "ok",
                   "quick_check": "ok", "foreign_key_check": "ok"},
    }
