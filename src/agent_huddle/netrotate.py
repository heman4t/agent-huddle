"""Rotate a stopped hub's TLS identity and invalidate the pairings for its old certificate."""
from contextlib import closing
import os
from pathlib import Path
import re
import secrets

from . import pairing, tlspin
from .discovery import binding_lock
from .grants import PairingStore, _private
from .leases import Lease


def _state(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='identity_rotation'").fetchone():
        return None
    row = db.execute("SELECT token,pin,machines,invites FROM identity_rotation WHERE singleton=1").fetchone()
    if (row is None or row[0] is not None and not re.fullmatch("[0-9a-f]{32}", str(row[0]))
            or not re.fullmatch("[0-9a-f]{64}", str(row[1]))):
        raise ValueError("invalid saved certificate rotation state")
    return row


def expected_pin(store):
    """Refuse an incomplete rotation. A fresh hub has no stored fingerprint until its first rotation."""
    try:
        store.path.lstat()
    except FileNotFoundError:
        return None
    with store._connection(read_only=True, operator=True) as db:
        row = _state(db)
    if row is not None and row[0] is not None:
        raise ValueError("certificate rotation is incomplete. Run serve --rotate-cert --yes to finish.")
    return bytes.fromhex(row[1]) if row else None


def _plan(db, hub):
    row = _state(db)
    if row and row[0] is not None:
        return row
    cert, key = hub / "cert.pem", hub / "key.pem"
    for path in (cert, key):
        try:
            _private(path)
        except FileNotFoundError:
            pass
    # A prior rotation recorded the authoritative pin. An owner can rotate again to repair missing or stale files.
    old_pin = row[1] if row else pairing.fingerprint(tlspin.load_certificate(cert)).hex()
    machines, = db.execute("SELECT count(*) FROM machines").fetchone()
    invites, = db.execute("SELECT count(*) FROM invites").fetchone()
    return None, old_pin, machines, invites


def _install(hub, token):
    cert, key = hub / "cert.pem", hub / "key.pem"
    staged_cert, staged_key = (hub / f".rotate-{token}-{path.name}" for path in (cert, key))
    # Only the interrupted rotation knows these private staging names. Its new identity has never been served.
    for path in (staged_cert, staged_key, cert, key):
        try:
            _private(path)
        except FileNotFoundError:
            continue
        if path in (staged_cert, staged_key):
            path.unlink()
    der = tlspin.create(staged_cert, staged_key)
    tlspin.server_context(staged_cert, staged_key)
    for staged, target in ((staged_key, key), (staged_cert, cert)):
        with staged.open("r+b") as stream:
            os.fsync(stream.fileno())
        os.replace(staged, target)
    if os.name != "nt":
        fd = os.open(hub, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    return pairing.fingerprint(der)


def rotate_certificate(root: Path, *, yes: bool):
    """Preview without writing. Apply or resume only while the hub and invite issuer are excluded."""
    store = PairingStore(root / "network.sqlite3")
    hub = root / "hub"
    if not hub.exists():
        raise ValueError("start the hub with serve before using --rotate-cert")
    _private(hub, directory=True)
    if not yes:
        with store._connection(read_only=True, operator=True) as db:
            token, old_pin, machines, invites = _plan(db, hub)
        return {"applied": False, "pending": token is not None, "machines": machines, "invites": invites,
                "short_key": pairing.short_key(bytes.fromhex(old_pin)),
                "next": "Stop the hub and run serve --rotate-cert --yes. All machines must pair again."}

    lock = hub / "serve.lock"
    try:
        _private(lock)
    except FileNotFoundError:
        pass
    held = Lease.try_acquire(lock)
    if held is None:
        raise ValueError("stop the running hub before rotating its certificate")
    with closing(held), binding_lock(hub):
        with store._connection(operator=True) as db:
            token, old_pin, machines, invites = _plan(db, hub)
            if token is None:
                token = secrets.token_hex(16)
                db.execute("""CREATE TABLE IF NOT EXISTS identity_rotation (
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1), token TEXT, pin TEXT NOT NULL,
                    machines INTEGER NOT NULL, invites INTEGER NOT NULL)""")
                db.execute("INSERT OR REPLACE INTO identity_rotation VALUES(1,?,?,?,?)", (token, old_pin, machines, invites))
                db.execute("DELETE FROM invites")
                db.execute("DELETE FROM machines")
        # The pending marker and revocation are durable before either published file changes, including under WAL.
        try:
            store._recover_seats()
            pin = _install(hub, token)
            with store._connection(operator=True) as db:
                db.execute("UPDATE identity_rotation SET token=NULL,pin=? WHERE singleton=1 AND token=?", (pin.hex(), token))
        except (OSError, ValueError) as error:
            raise ValueError(f"Previous credentials and invites have been revoked. "
                             f"Run serve --rotate-cert --yes to finish certificate rotation ({error}).") from None
    return {"applied": True, "machines": machines, "invites": invites, "short_key": pairing.short_key(pin),
            "next": "Restart the hub. Issue a new invite for each machine and replace its saved pairing."}
