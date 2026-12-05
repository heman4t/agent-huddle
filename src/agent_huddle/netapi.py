"""Version 1 network operations, applied inside the hub's authorized mailbox transaction."""
from __future__ import annotations

import argparse
from collections import OrderedDict, deque
from collections.abc import Callable
import ipaddress
import json
import math
import threading
import time

from . import pairing
from .channels import ProtocolError
from .mailbox_ops import tool_text


MAX_FRAME = 512 * 1024
V1_OPERATIONS = ("pair", "hello", "join", "send", "inbox", "show", "ack", "withdraw", "leave", "channels", "wait",
                 "lease", "roster", "capabilities", "wake-request")
TRANSPORT_OWNERSHIP = {"local-sqlite": "cooperative", "mcp-stdio": "adapter-held key, leased",
                       "huddle-https": "machine-bound"}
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


def _json_request(raw: bytes):
    if len(raw) > MAX_FRAME:
        raise WireError(413, "request exceeds 512 KiB")
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields)
    except (UnicodeError, ValueError, RecursionError):
        raise WireError(400, "invalid JSON request") from None


def _send_fields(raw: bytes) -> dict:
    fields = _json_request(raw)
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
        return apply_send(fields, box, seat)


def apply_send(fields, box, seat):
    """Apply already parsed send fields inside an authorized mailbox transaction."""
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


def transport_peer(value):
    if not isinstance(value, str) or "%" in value:
        raise ValueError("the transport peer must be a numeric IP address")
    try:
        peer = ipaddress.ip_address(value)
    except ValueError:
        raise ValueError("the transport peer must be a numeric IP address") from None
    if isinstance(peer, ipaddress.IPv6Address) and peer.ipv4_mapped is not None:
        return peer.ipv4_mapped
    return peer


class PairRateLimiter:
    """Allow five attempts per numeric transport peer in a rolling minute, shared across request threads."""

    def __init__(self, *, clock=time.monotonic, max_sources: int = 4096):
        if type(max_sources) is not int or max_sources < 1:
            raise ValueError("max_sources must be a positive integer")
        self._clock = clock
        self._max_sources = max_sources
        self._lock = threading.Lock()
        self._attempts: OrderedDict[str, deque[float]] = OrderedDict()

    def admit(self, peer_ip: str) -> str:
        """Charge one attempt and return the canonical address used for the grant's source check."""
        try:
            peer = str(transport_peer(peer_ip))
        except ValueError:
            raise WireError(400, "invalid transport peer address") from None

        with self._lock:
            now = self._clock()
            cutoff = now - 60
            # Peers are ordered by last admission. One expired eviction per call makes room for one new peer.
            if self._attempts:
                oldest = next(iter(self._attempts.values()))
                if oldest[-1] <= cutoff:
                    self._attempts.popitem(last=False)
            times = self._attempts.get(peer)
            if times is None:
                if len(self._attempts) >= self._max_sources:
                    raise WireError(429, "too many pairing attempts")
                times = self._attempts[peer] = deque()
            while times and times[0] <= cutoff:
                times.popleft()
            if len(times) >= 5:
                raise WireError(429, "too many pairing attempts")
            times.append(now)
            self._attempts.move_to_end(peer)
        return peer


def pair_v1(raw_bytes: bytes | Callable[[], bytes], *, peer_ip: str, fingerprint: bytes, store, limiter) -> dict:
    """Apply POST /v1/pair. peer_ip and fingerprint come from the transport.

    An HTTP caller passes a zero-argument body reader. It validates framing and rejects a length over
    MAX_FRAME before reading. A rate-limited request never invokes the reader or enters storage.
    """
    if type(fingerprint) is not bytes or len(fingerprint) != pairing.SIZE:
        raise ValueError("the hub fingerprint must be 32 bytes")
    peer = limiter.admit(peer_ip)
    fields = _json_request(raw_bytes() if callable(raw_bytes) else raw_bytes)
    if not isinstance(fields, dict) or fields.keys() != {"nonce", "proof"}:
        raise WireError(400, "pair requires exactly nonce and proof")
    decoded = {}
    for field in ("nonce", "proof"):
        try:
            decoded[field] = pairing.from_hex(fields[field])
        except ValueError:
            raise WireError(400, f"{field} must be 64 lowercase hexadecimal characters") from None
    return store.redeem(peer_ip=peer, fingerprint=fingerprint, nonce=decoded["nonce"], proof=decoded["proof"])
