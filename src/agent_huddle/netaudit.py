"""Remote send origins and quotas live with the message; the hub mirrors their public audit fields."""
from __future__ import annotations

import time

from .netapi import WireError


_FIELDS = "project,message_id,machine,size,at"
_BATCH = 128


def _has_origins(db):
    return db.execute("SELECT 1 FROM main.sqlite_master WHERE type='table' AND name='send_origins'").fetchone()


def origin(db, project, message_id):
    """Return the original machine or None for local messages, including in an older read-only mailbox."""
    if not _has_origins(db):
        return None
    row = db.execute("SELECT machine FROM main.send_origins WHERE project=? AND message_id=?",
                     (project, message_id)).fetchone()
    return row[0] if row else None


def prepare_send(db, *, project, message_id, machine_id):
    """Check provenance and rolling quotas while the caller owns the mailbox write reservation."""
    if not db.in_transaction:
        raise RuntimeError("prepare_send requires the mailbox write transaction")
    db.execute("""CREATE TABLE IF NOT EXISTS main.send_origins (
        project TEXT NOT NULL, message_id TEXT NOT NULL, machine TEXT NOT NULL, size INTEGER NOT NULL,
        at REAL NOT NULL, pending INTEGER NOT NULL DEFAULT 1, PRIMARY KEY(project,message_id),
        FOREIGN KEY(project,message_id) REFERENCES messages(project,message_id))""")
    db.execute("CREATE INDEX IF NOT EXISTS main.origin_machine_time ON send_origins(machine,at)")
    db.execute("CREATE INDEX IF NOT EXISTS main.origin_pending ON send_origins(pending) WHERE pending=1")
    key = (project, message_id)
    if db.execute("SELECT 1 FROM main.messages WHERE project=? AND message_id=?", key).fetchone():
        if origin(db, *key) != machine_id:
            raise WireError(403, "message unavailable")
        return
    now = time.time()
    minute, day = db.execute("SELECT coalesce(sum(at>?),0),count(*) FROM main.send_origins WHERE machine=? AND at>?",
                             (now - 60, machine_id, now - 86400)).fetchone()
    if minute >= 60 or day >= 1000:
        raise WireError(429, "send quota reached")


def record_send(db, *, project, message_id, machine_id, size, created_at):
    """Record the successful send before its transaction commits. A retry keeps the first row."""
    if not db.in_transaction:
        raise RuntimeError("record_send requires the mailbox write transaction")
    row = (project, message_id, machine_id, size, created_at)
    db.execute(f"INSERT INTO main.send_origins({_FIELDS}) VALUES(?,?,?,?,?) "
               "ON CONFLICT(project,message_id) DO NOTHING", row)
    existing = db.execute(f"SELECT {_FIELDS} FROM main.send_origins WHERE project=? AND message_id=?", row[:2]).fetchone()
    if existing != row:
        raise WireError(500, "send origin mismatch")


def flush_audit(store):
    """Mirror committed origins, then clear their pending flags in a separate, replayable mailbox commit."""
    try:
        store.path.with_name("mailbox.sqlite3").lstat()
    except FileNotFoundError:
        return
    while True:
        with store._connection(mailbox=True) as db:
            if not _has_origins(db):
                return
            rows = db.execute(f"SELECT {_FIELDS} FROM main.send_origins WHERE pending=1 LIMIT ?", (_BATCH,)).fetchall()
            if not rows:
                return
            db.execute("""CREATE TABLE IF NOT EXISTS net.send_audit (
                project TEXT NOT NULL, message_id TEXT NOT NULL, machine TEXT NOT NULL, size INTEGER NOT NULL,
                at REAL NOT NULL, PRIMARY KEY(project,message_id))""")
            db.executemany(f"INSERT INTO net.send_audit({_FIELDS}) VALUES(?,?,?,?,?) "
                           "ON CONFLICT(project,message_id) DO NOTHING", rows)
        # With WAL, a single transaction changing both files cannot guarantee a cross-file crash-atomic commit.
        # The mirror is already durable when these flags change. A replay verifies the exact mirrored facts.
        with store._connection(mailbox=True) as db:
            for row in rows:
                marked = db.execute(f"""UPDATE main.send_origins SET pending=0
                    WHERE ({_FIELDS})=(?,?,?,?,?) AND EXISTS (SELECT 1 FROM net.send_audit AS a
                        WHERE (a.project,a.message_id,a.machine,a.size,a.at)=
                              (send_origins.project,send_origins.message_id,send_origins.machine,
                               send_origins.size,send_origins.at))""", row)
                if marked.rowcount != 1:
                    raise WireError(500, "send audit mismatch")
        if len(rows) < _BATCH:
            return
