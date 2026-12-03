"""Track remote adapter attachments for the lifetime of a held seat."""
from __future__ import annotations

import hashlib
import re
import time

from .cli import ID_PATTERN, load_configuration
from .netapi import WireError, _json_request


_ATTACHMENT = re.compile(r"[0-9a-f]{32}")


def valid_attachment(value):
    return isinstance(value, str) and _ATTACHMENT.fullmatch(value) is not None


def _digest(value):
    if not valid_attachment(value):
        raise WireError(400, "invalid attachment")
    return hashlib.sha256(value.encode("ascii")).digest()


def _has_attachments(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='remote_attachments'").fetchone()


def require_attachment(db, project, identity, attachment):
    """A legacy seat accepts a key alone. A managed seat requires its live generation."""
    digest = None if attachment is None else _digest(attachment)
    exists = _has_attachments(db)
    if digest is None:
        if not exists or not db.execute("SELECT 1 FROM remote_attachments WHERE project=? AND identity=? LIMIT 1",
                                        (project, identity)).fetchone():
            return
    elif exists and db.execute("""SELECT 1 FROM remote_attachments WHERE project=? AND identity=?
                                 AND generation=? AND ended_at IS NULL""", (project, identity, digest)).fetchone():
        return
    raise WireError(403, "the current chat attachment is required")


def attach(db, project, identity, attachment, now):
    """Install a fresh generation, retaining retired digests until the seat is released."""
    if attachment is None:
        require_attachment(db, project, identity, None)
        return
    digest = _digest(attachment)
    db.execute("""CREATE TABLE IF NOT EXISTS remote_attachments (
        project TEXT NOT NULL, identity TEXT NOT NULL, generation BLOB NOT NULL, ended_at REAL,
        PRIMARY KEY(project,identity,generation),
        FOREIGN KEY(project,identity) REFERENCES remote_seats(project,identity) ON DELETE CASCADE)""")
    row = db.execute("SELECT ended_at FROM remote_attachments WHERE project=? AND identity=? AND generation=?",
                     (project, identity, digest)).fetchone()
    if row is not None:
        if row[0] is not None:
            raise WireError(403, "this chat attachment has ended")
        return  # Retry of the current process's join.
    db.execute("UPDATE remote_attachments SET ended_at=? WHERE project=? AND identity=? AND ended_at IS NULL",
               (now, project, identity))
    db.execute("INSERT INTO remote_attachments(project,identity,generation) VALUES(?,?,?)", (project, identity, digest))


def idled_at(db, project, identity, now):
    """Time of explicit close for a seat whose renewal timestamp was zeroed."""
    if _has_attachments(db):
        when, = db.execute("SELECT max(ended_at) FROM remote_attachments WHERE project=? AND identity=?",
                           (project, identity)).fetchone()
        if when is not None:
            return when
    return now


def lease_v1(raw, *, key, attachment, credential, peer_ip, store):
    from .netmail import _held_seat
    with store.seat_transaction(credential, peer_ip=peer_ip) as (db, grant):
        digest = _digest(attachment)
        seat = _held_seat(db, grant, load_configuration(store.path.parent), key, attachment)
        fields = _json_request(raw)
        if (not isinstance(fields, dict) or fields.keys() != {"agent", "active"}
                or not isinstance(fields["agent"], str) or type(fields["active"]) is not bool):
            raise WireError(400, "lease requires a seat and a boolean active flag")
        if fields["agent"] != seat.identity:
            raise WireError(403, "lease requires the held seat")
        active, now = fields["active"], time.time()
        if not active:
            db.execute("UPDATE remote_attachments SET ended_at=? WHERE project=? AND identity=? AND generation=?",
                       (now, seat.project, seat.identity, digest))
        db.execute("UPDATE remote_seats SET renewed_at=? WHERE project=? AND identity=? AND session=?",
                   (now if active else 0, seat.project, seat.identity, seat.session))
        return {"project": seat.project, "identity": seat.identity, "active": active}


def remote_lease(hub_id, *, key, attachment, agent, active, home=None, expected_project=None):
    """Renew this attachment or mark it idle over the pinned client connection."""
    from .remote import _post_pinned, _require_seat_key, _response_bytes
    _require_seat_key(key, "lease")
    if (not valid_attachment(attachment) or not isinstance(agent, str) or not ID_PATTERN.fullmatch(agent)
            or type(active) is not bool):
        raise ValueError("invalid remote lease request")

    def handle(response, record):
        if response.status != 200:
            raise ValueError(f"The hub refused the lease request (HTTP {response.status}).")
        receipt = _json_request(_response_bytes(response))
        if (not isinstance(receipt, dict) or receipt != {"project": record["project"], "identity": agent, "active": active}
                or receipt["active"] is not active):
            raise ValueError("Invalid lease response from the paired hub")
        return receipt

    headers = {"X-Huddle-Seat-Key": key, "X-Huddle-Attachment": attachment}
    return _post_pinned(hub_id, "/v1/lease", {"agent": agent, "active": active}, home=home,
                        expected_project=expected_project, label="lease", handle_response=handle,
                        extra_headers=headers, timeout=5 if active else 2)
