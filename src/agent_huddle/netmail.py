"""Authenticated mailbox operations for chats holding remote channel seats."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import time

from . import netaudit, netlease
from .channels import ProtocolError, parse_seat
from .cli import ID_PATTERN, load_configuration
from .mailbox_ops import LISTED, _ExistingMailbox, inbox_page, recipient_message, tool_text
from .netapi import WireError, _json_request, _send_fields, apply_send
from .netseats import _CHAT_KEY, grant_snapshot
from .wake import next_request


# The steps a recipient may record, as huddle_ack takes them; queued is where a message starts.
_ACK_STATES = frozenset(("received", "running", "completed", "failed"))


@dataclass(frozen=True)
class _Seat:
    project: str
    identity: str
    session: str = field(repr=False)
    channel: str


def _held_seat(db, grant, routes, key, attachment=None):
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
    netlease.require_attachment(db, project, row[0], attachment)
    return _Seat(project, row[0], session, channel)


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


def _seat_fields(raw, required, seat):
    fields = _json_request(raw)
    if (not isinstance(fields, dict) or fields.keys() != required or not isinstance(fields["agent"], str)
            or "id" in required and (not isinstance(fields["id"], str) or not ID_PATTERN.fullmatch(fields["id"]))):
        raise WireError(400, "invalid mailbox operation fields")
    if fields["agent"] != seat.identity:
        raise WireError(403, "operation requires the bound channel seat")
    return fields


def _change(operation, raw, box, seat, grant, private):
    if operation == "leave":
        _seat_fields(raw, {"agent"}, seat)
        role = parse_seat(box.routes[seat.project], seat.identity)[0]
        box.membership(seat.project, role, seat.channel, seat.session, leave=True)
        return {"project": seat.project, "identity": seat.identity, "channel": seat.channel, "status": "left"}
    fields = _seat_fields(raw, {"agent", "id"}, seat)
    ident = fields["id"]
    if any(value in ident for value in private):
        raise WireError(400, "message id contains a private authentication value")
    try:
        if not grant["send_allowed"]:
            raise WireError(403, "machine grant does not allow withdrawal")
        if netaudit.origin(box.db, seat.project, ident) != grant["machine_id"]:
            raise WireError(404, "message unavailable")
        message = box.withdraw(seat.project, seat.identity, ident, seat.session)
    except ProtocolError as error:
        public = tool_text(error)
        raise WireError(404 if public == "message unavailable" else 400, public) from None
    return {"message_id": message.message_id, "state": message.state}


def _public(result, private):
    visible = json.dumps(result)
    if any(value in visible for value in private):
        raise WireError(403, "mail contains a private authentication value")
    return result


def _renew(db, seat):
    db.execute("UPDATE remote_seats SET renewed_at=? WHERE project=? AND identity=? AND session=?",
               (time.time(), seat.project, seat.identity, seat.session))


def _queued(db, seat):
    rows = db.execute(f"""SELECT {",".join(LISTED)} FROM messages WHERE project=? AND recipient=?
        AND state='queued' AND expires_at>? AND body!='' ORDER BY created_at,message_id LIMIT 21""",
                      (seat.project, seat.identity, time.time())).fetchall()
    messages = [{**dict(zip(LISTED, row)), "from_machine": netaudit.origin(db, seat.project, row[0])} for row in rows[:20]]
    return {"messages": messages, "has_more": len(rows) > 20, "timed_out": not rows}


def wake_request_v1(raw, *, key, credential, peer_ip, store, check_peer, attachment=None):
    """Long-poll for the next addressed root request. Never expose other seats' IDs or a store-wide rowid."""
    private = (key, credential) if attachment is None else (key, credential, attachment)
    with store.seat_transaction(credential, peer_ip=peer_ip) as (db, grant):
        seat = _held_seat(db, grant, load_configuration(store.path.parent), key, attachment)
        fields = _seat_fields(raw, {"agent", "after", "seconds"}, seat)
        after, seconds = fields["after"], fields["seconds"]
        if after is not None and (not isinstance(after, str) or not ID_PATTERN.fullmatch(after)):
            raise WireError(400, "invalid request checkpoint")
        if type(seconds) not in (float, int) or not 0 <= seconds <= 45:
            raise WireError(400, "seconds must be between zero and 45")
        mid = next_request(db, seat.project, seat.identity, after)
        if mid is not None or not seconds:
            return _public({"message_id": mid}, private)

    from .mail_events import MailChanges
    deadline = time.monotonic() + seconds
    try:
        with MailChanges(store.path.parent) as changes:
            while True:
                # Subscribe before this query. The write reservation gives a coherent view even when a
                # filesystem hint arrived before SQLite finished publishing a commit.
                with store.seat_transaction(credential, peer_ip=peer_ip) as (db, grant):
                    current = _held_seat(db, grant, load_configuration(store.path.parent), key, attachment)
                    if current != seat:
                        raise WireError(403, "a held chat seat is required")
                    mid = next_request(db, seat.project, seat.identity, after)
                    if mid is not None or time.monotonic() >= deadline:
                        return _public({"message_id": mid}, private)
                # Check socket liveness without issuing repeated mailbox queries when nothing changed.
                while time.monotonic() < deadline:
                    check_peer(0)
                    if changes.wait(min(1, max(0, deadline - time.monotonic()))):
                        break
    except ConnectionAbortedError:
        raise
    except (OSError, NotImplementedError) as error:
        raise WireError(503, "mail change notification is unavailable on the hub") from error


def wait_v1(raw, *, key, credential, peer_ip, store, pause=time.sleep, attachment=None):
    """Release the database between polls. A concurrent local writer or revoker needs no notification socket."""
    started = time.monotonic()
    with store.seat_transaction(credential, peer_ip=peer_ip) as (db, grant):
        seat = _held_seat(db, grant, load_configuration(store.path.parent), key, attachment)
        private = (key, credential) if attachment is None else (key, credential, attachment)
        fields = _seat_fields(raw, {"agent", "seconds"}, seat)
        seconds = fields["seconds"]
        if type(seconds) not in (int, float) or not 0 < seconds <= 45:
            raise WireError(400, "seconds must be greater than zero and at most 45")
        deadline = started + seconds
        _renew(db, seat)
        result = _queued(db, seat)
        if result["messages"]:
            return _public(result, private)
    while True:
        pause(max(0, min(0.1, deadline - time.monotonic())))
        with grant_snapshot(store, credential, peer_ip) as (db, grant):
            active = _held_seat(db, grant, load_configuration(store.path.parent), key, attachment)
            if active != seat:
                raise WireError(403, "a held chat seat is required")
            if time.monotonic() < deadline and not _queued(db, seat)["messages"]:
                continue
        # Serialize the final notice and authorization with revoke, including on a WAL mailbox.
        with store.seat_transaction(credential, peer_ip=peer_ip) as (db, grant):
            active = _held_seat(db, grant, load_configuration(store.path.parent), key, attachment)
            if active != seat:
                raise WireError(403, "a held chat seat is required")
            result = _queued(db, seat)
            if result["messages"] or time.monotonic() >= deadline:
                return _public(result, private)


def mail_v1(operation, raw, *, key, credential, peer_ip, store, attachment=None):
    """Recheck machine, grant and current seat together with the mail operation and its provenance."""
    if operation not in ("send", "inbox", "show", "ack", "withdraw", "leave"):
        raise WireError(404, "unknown operation")
    with store.seat_transaction(credential, peer_ip=peer_ip) as (db, grant):
        routes = load_configuration(store.path.parent)
        seat = _held_seat(db, grant, routes, key, attachment)
        private = (key, credential) if attachment is None else (key, credential, attachment)
        machine = grant["machine_id"]
        box = _ExistingMailbox(db, routes)
        if operation == "send":
            if not grant["send_allowed"]:
                raise WireError(403, "machine grant does not allow sending")
            fields = _send_fields(raw)
            if fields["sender"] != seat.identity:
                raise WireError(403, "send requires the bound channel seat")
            if any(secret in value for value in fields.values() if isinstance(value, str) for secret in private):
                raise WireError(400, "message fields contain a private authentication value")
            box.retire_finished(project=seat.project)
            netaudit.prepare_send(db, project=seat.project, message_id=fields["id"], machine_id=machine)
            result = apply_send(fields, box, seat)
            netaudit.record_send(db, project=seat.project, message_id=fields["id"], machine_id=machine,
                                 size=len(fields["body"].encode("utf-8")), created_at=result["created_at"])
        elif operation == "ack":
            box.retire_finished(project=seat.project)
            try:
                result = _ack(raw, box, seat)
            except WireError as error:
                if any(secret in str(error) for secret in private):
                    raise WireError(400, "message id contains a private authentication value") from None
                raise
        elif operation in ("inbox", "show"):
            result = _read(operation, raw, box, seat)
        else:
            if operation == "withdraw":
                box.retire_finished(project=seat.project)
            result = _change(operation, raw, box, seat, grant, private)
        _public(result, private)
        if operation != "leave":
            _renew(db, seat)
    if operation == "send":
        # A post-commit failure leaves a durable audit entry. Retrying the original ID returns the same message.
        try:
            netaudit.flush_audit(store)
        except WireError as error:
            raise WireError(error.status, "message committed; retry the same ID to finish recording its audit") from None
    return result
