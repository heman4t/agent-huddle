"""Diagnostics that never open a Mailbox, initialize a database or run retention."""
from __future__ import annotations

from contextlib import closing
import os
from pathlib import Path
import sqlite3
import stat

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


def _sidecars(root: Path, name: str = "mailbox.sqlite3") -> set[str]:
    """WAL sidecar files present now. SQLite creates them for a WAL store even on a read-only open."""
    names = (name + "-shm", name + "-wal")
    present = {sidecar for sidecar in names if (root / sidecar).exists()}
    with (root / name).open("rb") as stream:
        wal = stream.read(20)[18:20] == b"\x02\x02"  # page-1 file format write/read versions; 2 is WAL
    if wal and len(present) < len(names) and not os.access(root, os.W_OK):
        raise ValueError(f"{name} is in WAL mode: SQLite must create its {name}-wal and {name}-shm sidecar files "
                         "beside the database even for a read-only check, but the directory is not writable")
    return present


def _grant_schema(db: sqlite3.Connection, version: int) -> None:
    """Check the tables used by a v1/v2 grant store without reading a secret hash or invite."""
    from .grants import MACHINE_ID

    expiry = (("grant_expires_at", "REAL"),) if version == 2 else ()
    tables = {
        "hub": (("singleton", "INTEGER"), ("hub_id", "TEXT")),
        "invites": (("invite_key", "BLOB"), ("expires", "REAL"), ("name", "TEXT"),
                    ("grant_json", "TEXT"), ("from_cidr", "TEXT")) + expiry,
        "machines": (("machine_id", "TEXT"), ("name", "TEXT"), ("project", "TEXT"),
                     ("secret_hash", "BLOB"), ("grant_json", "TEXT"), ("from_cidr", "TEXT")) + expiry,
    }
    nullable = {"singleton", "from_cidr", "grant_expires_at"}
    for table, layout in tables.items():
        if db.execute("SELECT type FROM sqlite_master WHERE name=?", (table,)).fetchone() != ("table",):
            raise ValueError("invalid grant table")
        columns = db.execute('SELECT name,upper(type),pk,"notnull" FROM pragma_table_info(?) ORDER BY cid',
                             (table,)).fetchall()
        expected = [(name, typ, i == 0, name not in nullable) for i, (name, typ) in enumerate(layout)]
        if columns != expected:
            raise ValueError("invalid grant table")
    row = db.execute("SELECT hub_id FROM hub WHERE singleton=1").fetchone()
    if row is None or not isinstance(row[0], str) or not MACHINE_ID.fullmatch(row[0]):
        raise ValueError("invalid hub identity record")


def _network(root: Path) -> dict | None:
    hub, path = root / "hub", root / "network.sqlite3"
    try:
        info = hub.lstat()
    except FileNotFoundError:
        info = None
    if info and (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError("expected a private hub directory")
    identity_files = (hub / "cert.pem", hub / "key.pem")
    if (not any(os.path.lexists(root / (path.name + suffix)) for suffix in ("", "-wal", "-shm", "-journal"))
            and not (info and stat.S_ISDIR(info.st_mode)
                     and any(os.path.lexists(p) for p in (*identity_files, hub / "listen.json")))):
        return None  # A service receipt or an empty directory can exist before the first serve.
    if not os.path.lexists(path):
        raise ValueError("network state is incomplete: missing pairing database")
    from . import pairing, tlspin
    from .grants import PairingStore, _private
    from .netcli import _saved_endpoint
    from .netrotate import _state

    store = PairingStore(path)
    try:
        store._files(path)  # Check the private database, its directory and any SQLite sidecars before opening it.
        _private(hub, directory=True)
        for p in (hub / "service.json", hub / "serve.lock", hub / "listen.json"):
            if os.path.lexists(p):
                _private(p)
    except (OSError, ValueError):
        raise ValueError("expected a private network database, hub directory and hub files") from None
    sidecars = _sidecars(root, path.name)
    try:
        with store._connection(read_only=True, operator=True) as db:
            version, = db.execute("PRAGMA user_version").fetchone()
            _grant_schema(db, version)
            if db.execute("PRAGMA quick_check(1)").fetchall() != [("ok",)]:
                raise ValueError("integrity check failed")
            rotation = _state(db)
    except (OSError, ValueError, sqlite3.Error):
        raise ValueError("network pairing database failed its schema or integrity checks") from None
    if rotation is not None and rotation[0] is not None:
        raise ValueError("certificate rotation is incomplete. Run serve --rotate-cert --yes to finish.")
    try:
        for p in identity_files:
            _private(p)
        tlspin.server_context(*identity_files)  # Loads the chain and checks the key, without opening a socket.
        pin = pairing.fingerprint(tlspin.load_certificate(identity_files[0])).hex()
    except (OSError, ValueError):
        raise ValueError("network TLS identity requires a matching private certificate and key") from None
    if rotation is not None and pin != rotation[1]:
        raise ValueError("network TLS identity differs from the saved hub fingerprint")
    try:
        endpoint = pairing.format_address(*_saved_endpoint(hub))
    except (OSError, ValueError, RecursionError):
        raise ValueError("invalid saved network listener settings") from None
    return {"schema_version": version, "configured_endpoint": endpoint,
            "sidecars_created": sorted(_sidecars(root, path.name) - sidecars),
            "checks": {"grant_schema": "ok", "quick_check": "ok", "tls_identity": "ok",
                       "listener": "ok", "rotation": "ok", "private_files": "ok"}}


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
    result = {
        "ready": True, "read_only": True, "project_count": len(routes),
        "sqlite_version": sqlite3.sqlite_version, "journal_mode": journal_mode,
        "sidecars_created": sorted(_sidecars(root) - sidecars),
        "checks": {"configuration": "ok", "channel_schema": "ok",
                   "quick_check": "ok", "foreign_key_check": "ok"},
    }
    network = _network(root)
    if network is not None:
        result["network"] = network
    return result
