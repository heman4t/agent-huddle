"""Version 1 network operations, applied inside the hub's authorized mailbox transaction."""
from __future__ import annotations

import argparse
import json
import math

from .channels import ProtocolError
from .mailbox_ops import tool_text


MAX_FRAME = 512 * 1024
_SEND_REQUIRED = {"sender", "recipient", "id", "body"}
_SEND_TEXT = _SEND_REQUIRED | {"reply_to", "kind"}


class WireError(ValueError):
    """A refusal safe to return to the caller with its HTTP status."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def _send_fields(raw: bytes) -> dict:
    if len(raw) > MAX_FRAME:
        raise WireError(413, "request exceeds 512 KiB")
    try:
        fields = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields)
    except (UnicodeError, ValueError, RecursionError):
        raise WireError(400, "invalid JSON request") from None
    if not isinstance(fields, dict) or not _SEND_REQUIRED <= fields.keys():
        raise WireError(400, "send requires sender, recipient, id and body")
    if fields.keys() - (_SEND_TEXT | {"ttl", "complete"}):
        raise WireError(400, "unknown send field")
    for key in fields.keys() & _SEND_TEXT:
        if not isinstance(fields[key], str):
            raise WireError(400, f"{key} must be a string")
        try:
            fields[key].encode("utf-8")
        except UnicodeEncodeError:
            raise WireError(400, f"{key} must contain valid Unicode") from None
    if "ttl" in fields:
        ttl = fields["ttl"]
        if type(ttl) not in (int, float):
            raise WireError(400, "ttl must be a number")
        try:
            finite = math.isfinite(ttl)
        except OverflowError:  # A JSON integer can exceed the range of a timestamp.
            finite = False
        if not finite:
            raise WireError(400, "ttl must be a finite number in the supported range")
    if "complete" in fields and type(fields["complete"]) is not bool:
        raise WireError(400, "complete must be a boolean")
    return fields


def send_v1(raw_bytes: bytes, *, authorized_mail) -> dict:
    """Apply POST /v1/send. The hub supplies a context yielding (mailbox, bound seat).

    The context must check the machine grant and current attachment in the same write
    transaction, roll back on an exception and commit on successful exit. Only that
    context supplies the project and session. An HTTP handler may return the receipt
    once this function returns.
    """
    fields = _send_fields(raw_bytes)
    with authorized_mail as (box, seat):
        if (fields["sender"] != seat.identity or not seat.session
                or seat.identity in box.routes[seat.project]):
            raise WireError(403, "send requires the bound channel seat")
        command = argparse.Namespace(project=seat.project, sender=seat.identity, session=seat.session,
                                     recipient=fields["recipient"], id=fields["id"], body=fields["body"],
                                     reply_to=fields.get("reply_to"), ttl=fields.get("ttl"),
                                     kind=fields.get("kind"), complete=fields.get("complete", False))
        try:
            message, holding = box.send(command)
        except ProtocolError as error:
            if str(error) == "channel seat requires its joined --session":
                raise WireError(409, "seat is no longer held") from None
            raise WireError(400, tool_text(error)) from None
    return {"message_id": message.message_id, "state": message.state, "kind": message.kind,
            "recipient": message.recipient, "recipient_seat": holding, "created_at": message.created_at,
            "updated_at": message.updated_at, "expires_at": message.expires_at}
