"""Authenticated mailbox operations for chats holding remote channel seats."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import time

from . import netaudit
from .channels import ProtocolError, parse_seat
from .cli import ID_PATTERN, load_configuration
from .mailbox_ops import _ExistingMailbox, inbox_page, recipient_message, tool_text
from .netapi import WireError, _json_request, _send_fields, apply_send
from .netseats import _CHAT_KEY

# The steps a recipient may record, as huddle_ack takes them; queued is where a message starts.
_ACK_STATES = frozenset(("received", "running", "completed", "failed"))


@dataclass(frozen=True)
class _Seat:
    project: str
    identity: str
    session: str = field(repr=False)


def _held_seat(db, grant, routes, key):
    if not isinstance(key, str) or not _CHAT_KEY.fullmatch(key):
        raise WireError(403, "a held chat seat is required")
    project, machine = grant["project"], grant["machine_id"]
    session = f"r.{machine}.{key}"
    row = db.execute("SELECT s.identity, r.role FROM seats s JOIN remote_seats r "
                     "ON s.project=r.project AND s.identity=r.identity AND s.session=r.session "
                     "WHERE s.project=? AND s.session=? AND r.machine_id=?", (project, session, machine)).fetchone()
    if row is None:
        raise WireError(403, "a held chat seat is required")
    try:
        role, channel = parse_seat(routes.get(project, ()), row[0])
    except ProtocolError:
        raise WireError(403, "seat outside the current project roster") from None
    if (role != row[1] or role not in grant["roles"] or channel is None
            or grant["channels"] is not None and channel not in grant["channels"]):
        raise WireError(403, "seat outside the current machine grant")
    return _Seat(project, row[0], session)


def _read(operation, raw, box, seat):
    fields = _json_request(raw)
    allowed = {"agent", "id"} if operation == "show" else {"agent", "limit", "offset"}
    if (not isinstance(fields, dict) or "agent" not in fields or not isinstance(fields["agent"], str)
            or fields.keys() - allowed):
        raise WireError(400, "invalid mailbox read fields")
    if fields["agent"] != seat.identity:
        raise WireError(403, "read requires the bound channel seat")
    if operation == "show":
        message_id = fields.get("id")
        if not isinstance(message_id, str) or not ID_PATTERN.fullmatch(message_id):
            raise WireError(400, "invalid message id")
        try:
            message = recipient_message(box, seat.project, seat.identity, message_id)
        except ProtocolError:
            raise WireError(404, "message unavailable") from None
        return {**message.payload(), "from_machine": netaudit.origin(box.db, seat.project, message_id)}
    limit, offset = fields.get("limit", 20), fields.get("offset", 0)
    if type(limit) is not int or type(offset) is not int or not 1 <= limit <= 50 or not 0 <= offset <= 1000000:
        raise WireError(400, "limit must be 1–50 and offset 0–1000000")
    page = inbox_page(box, seat.project, seat.identity, limit, offset)
    for row in page["messages"]:
        row["from_machine"] = netaudit.origin(box.db, seat.project, row["message_id"])
    return page


def _ack(raw, box, seat):
    """One acknowledgement step by the bound seat, through the CLI's state machine.

    Acknowledging is the recipient's own bookkeeping, so it needs no send grant. A missing ID and another seat's message
    answer alike, as for show.
    """
    fields = _json_request(raw)
    # The CLI checks the ID's pattern; a non-text ID would reach it as a TypeError.
    if (not isinstance(fields, dict) or fields.keys() != {"agent", "id", "state"}
            or not isinstance(fields["agent"], str) or not isinstance(fields["id"], str)):
        raise WireError(400, "ack requires exactly agent, id and state")
    if not isinstance(fields["state"], str) or fields["state"] not in _ACK_STATES:
        raise WireError(400, "state must be received, running, completed or failed")
    if fields["agent"] != seat.identity:
        raise WireError(403, "ack requires the bound channel seat")
    try:
        # _held_seat checked this session in the same transaction, so only the message's own rules can refuse here.
        message = box.ack(seat.project, seat.identity, fields["id"], fields["state"], seat.session)
    except ProtocolError as error:
        text = tool_text(error)
        raise WireError(404 if text == "message unavailable" else 400, text) from None
    return {"message_id": message.message_id, "state": message.state}


def mail_v1(operation, raw, *, key, credential, peer_ip, store):
    """Recheck machine, grant and current seat together with the mail operation and its provenance."""
    if operation not in ("send", "inbox", "show", "ack"):
        raise WireError(404, "unknown operation")
    with store.seat_transaction(credential, peer_ip=peer_ip) as (db, grant):
        routes = load_configuration(store.path.parent)
        seat = _held_seat(db, grant, routes, key)
        machine = grant["machine_id"]
        box = _ExistingMailbox(db, routes)
        if operation == "send":
            if not grant["send_allowed"]:
                raise WireError(403, "machine grant does not allow sending")
            fields = _send_fields(raw)
            if fields["sender"] != seat.identity:
                raise WireError(403, "send requires the bound channel seat")
            if any(key in value or credential in value for value in fields.values() if isinstance(value, str)):
                raise WireError(400, "message fields contain a private authentication value")
            box.retire_finished(project=seat.project)
            netaudit.prepare_send(db, project=seat.project, message_id=fields["id"], machine_id=machine)
            result = apply_send(fields, box, seat)
            netaudit.record_send(db, project=seat.project, message_id=fields["id"], machine_id=machine,
                                 size=len(fields["body"].encode("utf-8")), created_at=result["created_at"])
        elif operation == "ack":
            box.retire_finished(project=seat.project)  # as the CLI and the adapter before any write
            result = _ack(raw, box, seat)
        else:
            result = _read(operation, raw, box, seat)
            visible = json.dumps(result)
            if key in visible or credential in visible:
                raise WireError(403, "mail contains a private authentication value")
        db.execute("UPDATE remote_seats SET renewed_at=? WHERE project=? AND identity=? AND session=?",
                   (time.time(), seat.project, seat.identity, seat.session))
    if operation == "send":
        # A post-commit failure leaves a durable audit entry. Retrying the original ID returns the same message.
        try:
            netaudit.flush_audit(store)
        except WireError as error:
            raise WireError(error.status, "message committed; retry the same ID to finish recording its audit") from None
    return result
