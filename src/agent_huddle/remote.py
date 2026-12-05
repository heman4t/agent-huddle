"""Client side of version 1 pairing. The caller owns presentation and private storage."""
from __future__ import annotations

from collections.abc import Sequence
from contextlib import closing, ExitStack
from dataclasses import dataclass, field
from http.client import HTTPException, HTTPSConnection, HTTPResponse
import json
import math
import re
import socket
import ssl
import threading
import time

from . import pairing, tlspin
from .channels import CHANNEL
from .cli import DEFAULT_KIND, ID_PATTERN, KINDS
from .grants import grant_fields
from .netapi import MAX_FRAME, WireError, _json_request


class PairingError(ValueError):
    """A pairing failure safe to report to the owner."""


class _HubUnavailable(ValueError):
    """A temporary connectivity or capacity failure."""


class WakeConnection:
    """Interrupt the current paired listener's socket when its chat stops or reattaches."""

    # System DNS for a named hub can outlive a socket timeout. Rapid reattaches cannot pile up resolver threads.
    _connecting = threading.BoundedSemaphore(8)

    def __init__(self):
        self._lock = threading.Lock()
        self._stopped = False
        self._socket = None

    def connect(self, conn):
        if not self._connecting.acquire(blocking=False):
            raise _HubUnavailable("Paired listeners are already connecting.")
        try:
            conn.connect()
        finally:
            self._connecting.release()

    def attach(self, sock):
        with self._lock:
            if self._stopped:
                raise ConnectionAbortedError("the paired request listener was stopped")
            self._socket = sock

    def detach(self):
        with self._lock:
            self._socket = None

    def stop(self):
        with self._lock:
            self._stopped = True
            if self._socket is not None:
                try:
                    self._socket.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass  # The request thread already closed its socket.


class PairingOutcomeUnknown(PairingError):
    """The hub may have consumed the invite even though the client has no usable receipt."""

    def __init__(self, reason: str):
        super().__init__(f"{reason}. The hub may have paired this machine. Check remote list on the hub, "
                         "revoke any unrecognized machine, and use a new invite.")


@dataclass(frozen=True)
class PairedRemote:
    """The checked pairing reply and the certificate presented on the connection that delivered it."""

    reply: dict = field(repr=False)
    peer_der: bytes = field(repr=False)

    @property
    def short_key(self) -> str:
        return pairing.short_key(pairing.fingerprint(self.peer_der))


_MACHINE_ID = re.compile(r"[0-9a-f]{32}")
_CREDENTIAL = re.compile(r"ah1_([0-9a-f]{32})_[0-9a-f]{64}")
_SEAT_KEY = re.compile(r"m1-[A-Z2-7]{26}\Z")
_JOIN_FIELDS = frozenset({"project", "agent", "channel", "identity", "status", "selection"})
_JOIN_STATUSES = frozenset({"joined", "already_joined"})
_JOIN_SELECTIONS = frozenset({"explicit", "existing", "route", "default", "waiting", "takeover"})
_JOIN_ERRORS = {
    400: "The hub rejected the join request as invalid (HTTP 400).",
    401: "The hub refused the join authentication (HTTP 401).",
    403: "The hub refused the join as outside this machine's grant (HTTP 403).",
    409: "The requested seat is held or channel selection is ambiguous (HTTP 409).",
}
_MSG_STATES = frozenset({"queued", "received", "running", "completed", "failed", "withdrawn"})
_ACK_STATES = frozenset({"received", "running", "completed", "failed"})
_RECIPIENT_SEATS = frozenset({"held", "vacant", "not_a_seat"})
_SEND_FIELDS = frozenset({"message_id", "state", "kind", "recipient", "recipient_seat",
                          "created_at", "updated_at", "expires_at"})
_INBOX_ITEM_FIELDS = frozenset({"message_id", "sender", "state", "kind", "created_at", "expires_at", "from_machine"})
_SHOW_FIELDS = frozenset({"project", "message_id", "sender", "recipient", "reply_to", "body", "created_at",
                          "expires_at", "state", "updated_at", "kind", "expired", "from_machine"})
_LEAVE_FIELDS = frozenset({"project", "identity", "channel", "status"})
_WAIT_FIELDS = frozenset({"messages", "has_more", "timed_out"})
_CHANNELS_FIELDS = frozenset({"project", "role", "roles", "channels", "default_channel"})
_SEND_ERRORS = {
    400: "The hub rejected the send request as invalid (HTTP 400).",
    401: "The hub refused the send authentication (HTTP 401).",
    403: "The hub refused the send request for this seat or grant (HTTP 403).",
    409: "The seat is no longer held (HTTP 409).",
    413: "The send request exceeds 512 KiB (HTTP 413).",
    503: "The hub is temporarily busy (HTTP 503); retry with the same message ID.",
}
_INBOX_ERRORS = {
    400: "The hub rejected the inbox request as invalid (HTTP 400).",
    401: "The hub refused the inbox authentication (HTTP 401).",
    403: "The hub refused the inbox request for this seat or grant (HTTP 403).",
    503: "The hub is temporarily busy (HTTP 503).",
}
_SHOW_ERRORS = {
    400: "The hub rejected the show request as invalid (HTTP 400).",
    401: "The hub refused the show authentication (HTTP 401).",
    403: "The hub refused the show request for this seat or grant (HTTP 403).",
    404: "Message unavailable (HTTP 404).",
    503: "The hub is temporarily busy (HTTP 503).",
}
_ACK_ERRORS = {
    400: "The hub rejected the ack request as invalid (HTTP 400).",
    401: "The hub refused the ack authentication (HTTP 401).",
    403: "The hub refused the ack request for this seat or grant (HTTP 403).",
    404: "Message unavailable (HTTP 404).",
    409: "The seat is no longer held (HTTP 409).",
    503: "The hub is temporarily busy (HTTP 503).",
}
_WITHDRAW_ERRORS = {
    400: "The hub rejected the withdraw request as invalid (HTTP 400).",
    401: "The hub refused the withdraw authentication (HTTP 401).",
    403: "The hub refused the withdraw request for this seat or grant (HTTP 403).",
    404: "Message unavailable (HTTP 404).",
    409: "The seat is no longer held (HTTP 409).",
    503: "The hub is temporarily busy (HTTP 503).",
}
_LEAVE_ERRORS = {
    400: "The hub rejected the leave request as invalid (HTTP 400).",
    401: "The hub refused the leave authentication (HTTP 401).",
    403: "The hub refused the leave request for this seat or grant (HTTP 403).",
    409: "The seat is no longer held (HTTP 409).",
    503: "The hub is temporarily busy (HTTP 503).",
}
_WAIT_ERRORS = {
    400: "The hub rejected the wait request as invalid (HTTP 400).",
    401: "The hub refused the wait authentication (HTTP 401).",
    403: "The hub refused the wait request for this seat or grant (HTTP 403).",
    409: "The seat is no longer held (HTTP 409).",
    429: "Too many concurrent wait requests (HTTP 429).",
    503: "The hub is temporarily busy (HTTP 503).",
}
_CHANNELS_ERRORS = {
    400: "The hub rejected the channels request as invalid (HTTP 400).",
    401: "The hub refused the channels authentication (HTTP 401).",
    403: "The hub refused the channels request as outside this machine's grant (HTTP 403).",
    503: "The hub is temporarily busy (HTTP 503).",
}


def _response_bytes(response: HTTPResponse) -> bytes:
    length = response.length
    if (response.getheader("X-Huddle-Protocol") != "1"
            or (response.getheader("Content-Type") or "").split(";", 1)[0].strip().lower() != "application/json"):
        raise ValueError("Unrecognized protocol or content type in the hub response")
    if length is not None and length > MAX_FRAME:
        raise ValueError("Hub response exceeds 512 KiB")
    raw = response.read(MAX_FRAME + 1 if length is None else length)
    if len(raw) > MAX_FRAME:
        raise ValueError("Hub response exceeds 512 KiB")
    if length is not None and len(raw) != length:
        raise ValueError("Could not establish the complete hub response size")
    return raw


def _checked_reply(response: HTTPResponse, key: bytes, fp: bytes, nonce: bytes) -> dict:
    """Check the credential proof before interpreting the rest of the hub's JSON."""
    try:
        raw = _response_bytes(response)
    except ValueError as error:
        raise PairingOutcomeUnknown(str(error)) from None
    try:
        reply = _json_request(raw)
        if not isinstance(reply, dict):
            raise ValueError
        credential = reply["credential"]
        expected = pairing.server_proof(key, fp, nonce, credential)
        if not pairing.proof_matches(expected, pairing.from_hex(reply["server_proof"])):
            raise ValueError
    except (ValueError, KeyError):
        raise PairingOutcomeUnknown("The hub could not prove it knows the code") from None
    try:
        hub, machine = reply["hub_id"], reply["machine_id"]
        match = _CREDENTIAL.fullmatch(credential)
        if not isinstance(hub, str) or not _MACHINE_ID.fullmatch(hub) or not match or match[1] != machine:
            raise ValueError
        grant = {k: v for k, v in reply.items() if k not in ("credential", "server_proof", "hub_id", "machine_id")}
        grant_fields(**grant)
    except (ValueError, TypeError, KeyError):
        raise PairingOutcomeUnknown("Invalid pairing grant or machine identity") from None
    return reply


def pair_remote(line: str) -> PairedRemote:
    """Pair on the first reachable address. Only a connection failure before submission tries the next address."""
    invite = pairing.parse_join_line(line)
    key = pairing.invite_key(invite.code)
    context = tlspin.pairing_context()
    for host, port in invite.addresses:
        with closing(HTTPSConnection(host, port, context=context, timeout=5)) as conn:
            conn.auto_open = 0
            try:
                conn.connect()
                der = tlspin.peer_certificate(conn.sock)
            except (HTTPException, OSError):
                continue
            fp = pairing.fingerprint(der)
            if invite.pin is not None and not pairing.proof_matches(invite.pin, fp):
                raise PairingError("Hub certificate mismatch. Nothing sent.")
            nonce = pairing.new_nonce()
            body = json.dumps({"nonce": nonce.hex(), "proof": pairing.client_proof(key, fp, nonce).hex()}).encode("ascii")
            try:
                conn.request("POST", "/v1/pair", body=body,
                             headers={"Content-Type": "application/json", "X-Huddle-Protocol": "1",
                                      "Connection": "close"})
                with closing(conn.getresponse()) as response:
                    if response.status != 200:
                        if response.status == 401:
                            raise PairingError("Pairing refused (401). Check the code or ask for a new invite.")
                        if response.status == 429:
                            raise PairingError("Too many pairing attempts (429). Retry after the rate limit window.")
                        raise PairingError(f"The hub refused the pairing request (HTTP {response.status}).")
                    return PairedRemote(_checked_reply(response, key, fp, nonce), der)
            except (OSError, HTTPException):
                raise PairingOutcomeUnknown("Pairing response lost after submission") from None
    raise PairingError("Hub unreachable. Nothing sent.")


def _checked_status(response, record):
    """Return only the wire's public fields, including the hub's current grant for this credential."""
    try:
        hello = _json_request(_response_bytes(response))
        if (not isinstance(hello, dict) or hello.keys() != {"hub_id", "project", "grant", "server_version", "protocol"}
                or hello["hub_id"] != record["hub_id"] or hello["project"] != record["project"]
                or type(hello["protocol"]) is not int or hello["protocol"] != 1):
            raise ValueError
        version = hello["server_version"]
        if (not isinstance(version, str) or len(version) > 64
                or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:[-+.][0-9A-Za-z.+-]+)?", version)):
            raise ValueError
        grant = hello["grant"]
        if not isinstance(grant, dict) or grant.keys() != {"roles", "channels", "aliases", "default_channel", "send_allowed"}:
            raise ValueError
        grant_fields(**grant, project=hello["project"], repo_ids=[], addresses=record["addresses"])
        if record["credential"] in json.dumps(hello):
            raise ValueError
    except (ValueError, TypeError, KeyError):
        raise ValueError("Invalid hello response from the paired hub") from None
    return hello


def _post_pinned(hub_id, path: str, payload: dict, *, home=None, expected_project=None,
                 label: str, handle_response, extra_headers: dict[str, str] | None = None,
                 timeout: float = 5, cancel: WakeConnection | None = None):
    """POST JSON to a paired hub after TLS verification and exact DER comparison on the same socket.

    Only a connection failure before HTTP submission tries the next saved address. Once the request is sent,
    never retry transparently on another address or connection.
    """
    from .clientconf import load_saved_pairing
    saved = load_saved_pairing(hub_id, home=home)
    if expected_project is not None and saved.record["project"] != expected_project:
        raise ValueError("Workspace project differs from the saved pairing. No credential sent.")
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8") if payload else b"{}"
    if len(body) > MAX_FRAME:
        raise ValueError("Request body exceeds 512 KiB. No credential sent.")
    context = tlspin.pinned_context(saved.peer_der)
    headers = {
        "Authorization": "Bearer " + saved.record["credential"], "Content-Type": "application/json",
        "X-Huddle-Protocol": "1", "Connection": "close",
    }
    if extra_headers:
        headers.update(extra_headers)
    deadline = time.monotonic() + timeout
    for address in saved.record["addresses"]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        host, port = pairing.parse_address(address)
        if cancel is not None:
            cancel.attach(None)  # Reject a retired listener even before the first connect or address retry.
        # No connected socket to interrupt during connect/handshake. Bound that phase independently of the wait.
        connect_timeout = min(remaining, 2) if cancel is not None else remaining
        with closing(HTTPSConnection(host, port, context=context, timeout=connect_timeout)) as conn, ExitStack() as call:
            conn.auto_open = 0
            cert_mismatch = False
            try:
                if cancel is None:
                    conn.connect()
                else:
                    cancel.connect(conn)
                tlspin.check_pin(conn.sock, saved.peer_der)
            except ssl.SSLCertVerificationError:
                cert_mismatch = True
            except (OSError, HTTPException):
                continue
            if cert_mismatch:
                raise ValueError("Hub certificate mismatch. No credential sent.")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if cancel is not None:
                cancel.attach(conn.sock)
                call.callback(cancel.detach)
            conn.sock.settimeout(remaining)
            lost = False
            try:
                conn.request("POST", path, body=body, headers=headers)
                with closing(conn.getresponse()) as response:
                    result = handle_response(response, saved.record)
                    attachment = headers.get("X-Huddle-Attachment")
                    if attachment and attachment in json.dumps(result):
                        raise ValueError("Invalid response from the paired hub")
                    return result
            except (OSError, HTTPException):
                lost = True
            if lost:
                raise _HubUnavailable(f"Could not read the {label} response from the paired hub.")
    raise _HubUnavailable("Hub unreachable. No credential sent.")


def remote_status(hub_id, *, home=None, expected_project=None) -> dict:
    """Read current hub status. Every address must pass TLS verification and exact DER comparison before HTTP."""
    def handle(response, record):
        if response.status != 200:
            raise ValueError(f"The hub refused the status request (HTTP {response.status}).")
        return _checked_status(response, record)

    return _post_pinned(hub_id, "/v1/hello", {}, home=home, expected_project=expected_project,
                        label="status", handle_response=handle)


def _checked_join(response, record, *, role: str, key: str, channel: str | None, routes: list[str]) -> dict:
    """Validate the public seat-join receipt returned by POST /v1/join."""
    if response.status != 200:
        raise WireError(response.status, _JOIN_ERRORS.get(response.status,
                        f"The hub refused the join request (HTTP {response.status})."))
    invalid = False
    try:
        reply = _json_request(_response_bytes(response))
        if not isinstance(reply, dict):
            raise ValueError
        status = reply.get("status")
        selection = reply.get("selection")
        if (not isinstance(status, str) or status not in _JOIN_STATUSES
                or not isinstance(selection, str) or selection not in _JOIN_SELECTIONS
                or (status == "already_joined") != (selection == "existing")):
            raise ValueError
        if selection == "takeover":
            expected_keys = _JOIN_FIELDS | {"previous_holder_idle_seconds"}
            idle = reply.get("previous_holder_idle_seconds")
            if type(idle) is not int or idle < 0:
                raise ValueError
        else:
            expected_keys = _JOIN_FIELDS
        if reply.keys() != expected_keys:
            raise ValueError
        joined_channel = reply["channel"]
        if (reply["project"] != record["project"] or reply["agent"] != role
                or not isinstance(joined_channel, str) or not CHANNEL.fullmatch(joined_channel)
                or channel is not None and joined_channel != channel
                or selection == "explicit" and channel is None
                or selection == "route" and joined_channel not in routes
                or reply["identity"] != f"{role}-{joined_channel}"):
            raise ValueError
        serialized = json.dumps(reply)
        if record["credential"] in serialized or key in serialized:
            raise ValueError
    except (ValueError, TypeError, KeyError):
        invalid = True
    if invalid:
        raise ValueError("Invalid join response from the paired hub")
    return reply


def remote_join(hub_id, *, role: str, key: str, channel: str | None = None,
                routes: Sequence[str] | None = None, home=None, expected_project=None, attachment=None) -> dict:
    """Claim one channel seat on a paired hub over the pinned status TLS path, with no retry after submission."""
    if not isinstance(role, str) or not ID_PATTERN.fullmatch(role):
        raise ValueError("Invalid role for remote join")
    if not isinstance(key, str) or not _SEAT_KEY.fullmatch(key):
        raise ValueError("Invalid seat key for remote join")
    if channel is not None and (not isinstance(channel, str) or not CHANNEL.fullmatch(channel)):
        raise ValueError("Invalid channel name for remote join")
    if routes is None:
        route_list: list[str] = []
    elif isinstance(routes, (list, tuple)):
        route_list = list(routes)
    else:
        raise ValueError("Invalid routes for remote join")
    if (any(not isinstance(item, str) or not CHANNEL.fullmatch(item) for item in route_list)
            or len(set(route_list)) != len(route_list)):
        raise ValueError("Routes must be unique valid channel names")
    payload: dict[str, object] = {"role": role, "key": key}
    if channel is not None:
        payload["channel"] = channel
    if route_list:
        payload["routes"] = route_list
    return _post_pinned(
        hub_id, "/v1/join", payload, home=home, expected_project=expected_project, label="join",
        extra_headers=_seat_headers(key, attachment) if attachment is not None else None,
        handle_response=lambda response, record: _checked_join(
            response, record, role=role, key=key, channel=channel, routes=route_list))


def _finite_number(value) -> bool:
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _valid_from_machine(value) -> bool:
    return value is None or (isinstance(value, str) and bool(_MACHINE_ID.fullmatch(value)))


def _require_seat_key(key: str, operation: str) -> None:
    if not isinstance(key, str) or not _SEAT_KEY.fullmatch(key):
        raise ValueError(f"Invalid seat key for remote {operation}")


def _seat_headers(key: str, attachment: str | None = None) -> dict[str, str]:
    """Validate and return the private seat-key header plus optional 32-hex fencing attachment header."""
    if not isinstance(key, str) or not _SEAT_KEY.fullmatch(key):
        raise ValueError("Invalid seat key")
    headers = {"X-Huddle-Seat-Key": key}
    if attachment is not None:
        if not isinstance(attachment, str) or not _MACHINE_ID.fullmatch(attachment):
            raise ValueError("Invalid attachment token")
        headers["X-Huddle-Attachment"] = attachment
    return headers


def _checked_send(response, record, *, key: str, recipient: str, message_id: str, expected_kind: str) -> dict:
    """Validate the public receipt returned by POST /v1/send."""
    if response.status != 200:
        raise ValueError(_SEND_ERRORS.get(response.status,
                                          f"The hub refused the send request (HTTP {response.status})."))
    invalid = False
    try:
        reply = _json_request(_response_bytes(response))
        if (not isinstance(reply, dict) or reply.keys() != _SEND_FIELDS
                or reply["message_id"] != message_id or reply["recipient"] != recipient
                or not isinstance(reply["state"], str) or reply["state"] not in _MSG_STATES
                or reply["kind"] != expected_kind
                or not isinstance(reply["recipient_seat"], str) or reply["recipient_seat"] not in _RECIPIENT_SEATS
                or not _finite_number(reply["created_at"]) or not _finite_number(reply["updated_at"])
                or not _finite_number(reply["expires_at"])
                or reply["updated_at"] < reply["created_at"] or reply["expires_at"] < reply["created_at"]):
            raise ValueError
        serialized = json.dumps(reply)
        if record["credential"] in serialized or key in serialized:
            raise ValueError
    except (ValueError, TypeError, KeyError):
        invalid = True
    if invalid:
        raise ValueError("Invalid send response from the paired hub")
    return reply


def remote_send(hub_id, *, key: str, sender: str, recipient: str, message_id: str, body: str,
                reply_to: str | None = None, ttl: int | float | None = None, kind: str | None = None,
                complete: bool = False, home=None, expected_project=None, attachment=None) -> dict:
    """Send one message over POST /v1/send using the pinned TLS path and X-Huddle-Seat-Key.

    The caller supplies message_id so explicit retries remain idempotent; never auto-retry after submission.
    """
    _require_seat_key(key, "send")
    if not isinstance(sender, str) or not ID_PATTERN.fullmatch(sender):
        raise ValueError("Invalid sender for remote send")
    if not isinstance(recipient, str) or not ID_PATTERN.fullmatch(recipient):
        raise ValueError("Invalid recipient for remote send")
    if not isinstance(message_id, str) or not ID_PATTERN.fullmatch(message_id):
        raise ValueError("Invalid message_id for remote send")
    if not isinstance(body, str) or not body.strip():
        raise ValueError("Invalid body for remote send")
    try:
        encoded_body = body.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("Message body must contain valid Unicode") from None
    if len(encoded_body) > 65536:
        raise ValueError("Message body exceeds 65536 UTF-8 bytes")
    if reply_to is not None and (not isinstance(reply_to, str) or not ID_PATTERN.fullmatch(reply_to)):
        raise ValueError("Invalid reply_to for remote send")
    if ttl is not None and (not _finite_number(ttl) or ttl <= 0 or ttl > 86400):
        raise ValueError("Invalid ttl for remote send")
    if kind is not None and (not isinstance(kind, str) or kind not in KINDS):
        raise ValueError("Invalid kind for remote send")
    if type(complete) is not bool:
        raise ValueError("complete must be a boolean")
    if complete and reply_to is None:
        raise ValueError("complete requires reply_to")
    payload: dict[str, object] = {"sender": sender, "recipient": recipient, "id": message_id, "body": body}
    if reply_to is not None:
        payload["reply_to"] = reply_to
    if ttl is not None:
        payload["ttl"] = ttl
    if kind is not None:
        payload["kind"] = kind
    if complete:
        payload["complete"] = True
    expected_kind = DEFAULT_KIND if kind is None else kind
    return _post_pinned(
        hub_id, "/v1/send", payload, home=home, expected_project=expected_project, label="send",
        extra_headers=_seat_headers(key, attachment),
        handle_response=lambda response, record: _checked_send(
            response, record, key=key, recipient=recipient, message_id=message_id, expected_kind=expected_kind))


def _checked_inbox(response, record, *, key: str, max_items: int) -> dict:
    """Validate the paged inbox listing returned by POST /v1/inbox."""
    if response.status != 200:
        raise ValueError(_INBOX_ERRORS.get(response.status,
                                           f"The hub refused the inbox request (HTTP {response.status})."))
    invalid = False
    try:
        reply = _json_request(_response_bytes(response))
        if (not isinstance(reply, dict) or reply.keys() != {"messages", "has_more"}
                or type(reply["has_more"]) is not bool or not isinstance(reply["messages"], list)
                or len(reply["messages"]) > max_items):
            raise ValueError
        if any(not _valid_inbox_item(item) for item in reply["messages"]):
            raise ValueError
        serialized = json.dumps(reply)
        if record["credential"] in serialized or key in serialized:
            raise ValueError
    except (ValueError, TypeError, KeyError):
        invalid = True
    if invalid:
        raise ValueError("Invalid inbox response from the paired hub")
    return reply


def remote_inbox(hub_id, *, key: str, agent: str, limit: int | None = None, offset: int | None = None,
                 home=None, expected_project=None, attachment=None) -> dict:
    """List one page of unfinished mail for a held remote seat over POST /v1/inbox."""
    _require_seat_key(key, "inbox")
    if not isinstance(agent, str) or not ID_PATTERN.fullmatch(agent):
        raise ValueError("Invalid agent for remote inbox")
    if limit is not None and (type(limit) is not int or limit < 1 or limit > 50):
        raise ValueError("limit must be an integer between 1 and 50")
    if offset is not None and (type(offset) is not int or offset < 0 or offset > 1_000_000):
        raise ValueError("offset must be an integer between 0 and 1000000")
    payload: dict[str, object] = {"agent": agent}
    if limit is not None:
        payload["limit"] = limit
    if offset is not None:
        payload["offset"] = offset
    max_items = 20 if limit is None else limit
    return _post_pinned(
        hub_id, "/v1/inbox", payload, home=home, expected_project=expected_project, label="inbox",
        extra_headers=_seat_headers(key, attachment),
        handle_response=lambda response, record: _checked_inbox(response, record, key=key, max_items=max_items))


def _checked_show(response, record, *, key: str, agent: str, message_id: str) -> dict:
    """Validate one message payload plus from_machine returned by POST /v1/show."""
    if response.status != 200:
        raise ValueError(_SHOW_ERRORS.get(response.status,
                                          f"The hub refused the show request (HTTP {response.status})."))
    invalid = False
    try:
        reply = _json_request(_response_bytes(response))
        if (not isinstance(reply, dict) or reply.keys() != _SHOW_FIELDS
                or reply["project"] != record["project"]
                or reply["message_id"] != message_id
                or reply["recipient"] != agent
                or not isinstance(reply["sender"], str) or not ID_PATTERN.fullmatch(reply["sender"])
                or reply["reply_to"] is not None
                and (not isinstance(reply["reply_to"], str) or not ID_PATTERN.fullmatch(reply["reply_to"]))
                or not isinstance(reply["body"], str)
                or not _finite_number(reply["created_at"]) or not _finite_number(reply["updated_at"])
                or not _finite_number(reply["expires_at"])
                or reply["updated_at"] < reply["created_at"] or reply["expires_at"] < reply["created_at"]
                or not isinstance(reply["state"], str) or reply["state"] not in _MSG_STATES
                or not isinstance(reply["kind"], str) or reply["kind"] not in KINDS
                or type(reply["expired"]) is not bool
                or not _valid_from_machine(reply["from_machine"])):
            raise ValueError
        serialized = json.dumps(reply)
        if record["credential"] in serialized or key in serialized:
            raise ValueError
    except (ValueError, TypeError, KeyError):
        invalid = True
    if invalid:
        raise ValueError("Invalid show response from the paired hub")
    return reply


def remote_show(hub_id, *, key: str, agent: str, message_id: str, home=None, expected_project=None,
                attachment=None) -> dict:
    """Read one message addressed to a held remote seat over POST /v1/show."""
    _require_seat_key(key, "show")
    if not isinstance(agent, str) or not ID_PATTERN.fullmatch(agent):
        raise ValueError("Invalid agent for remote show")
    if not isinstance(message_id, str) or not ID_PATTERN.fullmatch(message_id):
        raise ValueError("Invalid message_id for remote show")
    payload = {"agent": agent, "id": message_id}
    return _post_pinned(
        hub_id, "/v1/show", payload, home=home, expected_project=expected_project, label="show",
        extra_headers=_seat_headers(key, attachment),
        handle_response=lambda response, record: _checked_show(
            response, record, key=key, agent=agent, message_id=message_id))


def _valid_inbox_item(item, *, expected_state: str | None = None) -> bool:
    if (not isinstance(item, dict) or item.keys() != _INBOX_ITEM_FIELDS
            or not isinstance(item["message_id"], str) or not ID_PATTERN.fullmatch(item["message_id"])
            or not isinstance(item["sender"], str) or not ID_PATTERN.fullmatch(item["sender"])
            or not isinstance(item["state"], str) or item["state"] not in _MSG_STATES
            or expected_state is not None and item["state"] != expected_state
            or not isinstance(item["kind"], str) or item["kind"] not in KINDS
            or not _finite_number(item["created_at"]) or not _finite_number(item["expires_at"])
            or item["expires_at"] < item["created_at"]
            or not _valid_from_machine(item["from_machine"])):
        return False
    return True


def _checked_state_reply(response, record, *, key: str, attachment: str | None, message_id: str,
                         expected_state: str, errors: dict[int, str], label: str) -> dict:
    if response.status != 200:
        raise ValueError(errors.get(response.status, f"The hub refused the {label} request (HTTP {response.status})."))
    invalid = False
    try:
        reply = _json_request(_response_bytes(response))
        if (not isinstance(reply, dict) or reply.keys() != {"message_id", "state"}
                or reply["message_id"] != message_id or reply["state"] != expected_state):
            raise ValueError
        serialized = json.dumps(reply)
        if record["credential"] in serialized or key in serialized or (attachment is not None and attachment in serialized):
            raise ValueError
    except (ValueError, TypeError, KeyError):
        invalid = True
    if invalid:
        raise ValueError(f"Invalid {label} response from the paired hub")
    return reply


def remote_ack(hub_id, *, key: str, agent: str, message_id: str, state: str,
               attachment: str | None = None, home=None, expected_project=None) -> dict:
    """Acknowledge one message addressed to a held remote seat over POST /v1/ack."""
    headers = _seat_headers(key, attachment)
    if not isinstance(agent, str) or not ID_PATTERN.fullmatch(agent):
        raise ValueError("Invalid agent for remote ack")
    if not isinstance(message_id, str) or not ID_PATTERN.fullmatch(message_id):
        raise ValueError("Invalid message_id for remote ack")
    if not isinstance(state, str) or state not in _ACK_STATES:
        raise ValueError("Invalid state for remote ack")
    payload = {"agent": agent, "id": message_id, "state": state}
    return _post_pinned(
        hub_id, "/v1/ack", payload, home=home, expected_project=expected_project, label="ack",
        extra_headers=headers,
        handle_response=lambda response, record: _checked_state_reply(
            response, record, key=key, attachment=attachment, message_id=message_id, expected_state=state,
            errors=_ACK_ERRORS, label="ack"))


def remote_withdraw(hub_id, *, key: str, agent: str, message_id: str,
                    attachment: str | None = None, home=None, expected_project=None) -> dict:
    """Withdraw one message sent by a held remote seat over POST /v1/withdraw."""
    headers = _seat_headers(key, attachment)
    if not isinstance(agent, str) or not ID_PATTERN.fullmatch(agent):
        raise ValueError("Invalid agent for remote withdraw")
    if not isinstance(message_id, str) or not ID_PATTERN.fullmatch(message_id):
        raise ValueError("Invalid message_id for remote withdraw")
    payload = {"agent": agent, "id": message_id}
    return _post_pinned(
        hub_id, "/v1/withdraw", payload, home=home, expected_project=expected_project, label="withdraw",
        extra_headers=headers,
        handle_response=lambda response, record: _checked_state_reply(
            response, record, key=key, attachment=attachment, message_id=message_id, expected_state="withdrawn",
            errors=_WITHDRAW_ERRORS, label="withdraw"))


def _checked_leave(response, record, *, key: str, attachment: str | None, agent: str) -> dict:
    if response.status != 200:
        raise ValueError(_LEAVE_ERRORS.get(response.status,
                                           f"The hub refused the leave request (HTTP {response.status})."))
    invalid = False
    try:
        reply = _json_request(_response_bytes(response))
        if (not isinstance(reply, dict) or reply.keys() != _LEAVE_FIELDS
                or reply["project"] != record["project"]
                or reply["identity"] != agent
                or not isinstance(reply["channel"], str) or not CHANNEL.fullmatch(reply["channel"])
                or not agent.endswith("-" + reply["channel"])
                or not ID_PATTERN.fullmatch(agent[:-(len(reply["channel"]) + 1)])
                or reply["status"] != "left"):
            raise ValueError
        serialized = json.dumps(reply)
        if record["credential"] in serialized or key in serialized or (attachment is not None and attachment in serialized):
            raise ValueError
    except (ValueError, TypeError, KeyError):
        invalid = True
    if invalid:
        raise ValueError("Invalid leave response from the paired hub")
    return reply


def remote_leave(hub_id, *, key: str, agent: str, attachment: str | None = None,
                 home=None, expected_project=None) -> dict:
    """Release a held remote seat over POST /v1/leave."""
    headers = _seat_headers(key, attachment)
    if not isinstance(agent, str) or not ID_PATTERN.fullmatch(agent):
        raise ValueError("Invalid agent for remote leave")
    return _post_pinned(
        hub_id, "/v1/leave", {"agent": agent}, home=home, expected_project=expected_project, label="leave",
        extra_headers=headers,
        handle_response=lambda response, record: _checked_leave(
            response, record, key=key, attachment=attachment, agent=agent))


def _checked_wait(response, record, *, key: str, attachment: str | None) -> dict:
    if response.status != 200:
        raise ValueError(_WAIT_ERRORS.get(response.status,
                                          f"The hub refused the wait request (HTTP {response.status})."))
    invalid = False
    try:
        reply = _json_request(_response_bytes(response))
        if (not isinstance(reply, dict) or reply.keys() != _WAIT_FIELDS
                or type(reply["has_more"]) is not bool or type(reply["timed_out"]) is not bool
                or not isinstance(reply["messages"], list) or len(reply["messages"]) > 20
                or reply["timed_out"] != (not reply["messages"]) or reply["timed_out"] and reply["has_more"]):
            raise ValueError
        if any(not _valid_inbox_item(item, expected_state="queued") for item in reply["messages"]):
            raise ValueError
        serialized = json.dumps(reply)
        if record["credential"] in serialized or key in serialized or (attachment is not None and attachment in serialized):
            raise ValueError
    except (ValueError, TypeError, KeyError):
        invalid = True
    if invalid:
        raise ValueError("Invalid wait response from the paired hub")
    return reply


def remote_wake_request(hub_id, *, key: str, agent: str, after: str | None, seconds: float,
                        attachment=None, home=None, expected_project=None, cancel: WakeConnection | None = None) -> str | None:
    """Read one eligible request ID for this exact attachment; a legacy inbox cannot distinguish all replies."""
    headers = _seat_headers(key, attachment)
    if (not isinstance(agent, str) or not ID_PATTERN.fullmatch(agent)
            or after is not None and (not isinstance(after, str) or not ID_PATTERN.fullmatch(after))
            or not _finite_number(seconds) or not 0 <= seconds <= 45):
        raise ValueError("invalid wake-request fields")

    started = time.monotonic()

    def checked(response, record):
        if response.status == 404:
            raise ValueError("the paired hub does not support wake on request; upgrade the hub")
        if response.status in (429, 503):
            raise _HubUnavailable(_WAIT_ERRORS[response.status])
        if response.status != 200:
            raise ValueError(_WAIT_ERRORS.get(response.status, f"Wake request refused (HTTP {response.status})."))
        reply = _json_request(_response_bytes(response))
        if not isinstance(reply, dict) or reply.keys() != {"message_id"}:
            raise ValueError("invalid wake-request response")
        mid = reply["message_id"]
        if mid is not None and (not isinstance(mid, str) or not ID_PATTERN.fullmatch(mid)
                or any(secret and secret in mid for secret in (key, record["credential"], attachment))):
            raise ValueError("invalid wake-request ID")
        if mid is None and seconds >= 1 and time.monotonic() - started < seconds - 0.25:
            raise _HubUnavailable("The hub returned an empty wake request before the wait elapsed.")
        return mid

    try:
        return _post_pinned(hub_id, "/v1/wake-request", {"agent": agent, "after": after, "seconds": seconds},
                            home=home, expected_project=expected_project, label="wake-request",
                            extra_headers=headers, timeout=seconds + 5.0, handle_response=checked, cancel=cancel)
    except _HubUnavailable as error:
        # Wake listeners retry transient network/capacity failures and stop on auth or protocol errors.
        raise ConnectionError(str(error)) from None


def remote_wait(hub_id, *, key: str, agent: str, seconds: int | float,
                attachment: str | None = None, home=None, expected_project=None) -> dict:
    """Long-poll for eligible queued mail on a held remote seat over POST /v1/wait."""
    headers = _seat_headers(key, attachment)
    if not isinstance(agent, str) or not ID_PATTERN.fullmatch(agent):
        raise ValueError("Invalid agent for remote wait")
    if not _finite_number(seconds) or seconds <= 0 or seconds > 45:
        raise ValueError("seconds must be a finite number in (0, 45]")
    return _post_pinned(
        hub_id, "/v1/wait", {"agent": agent, "seconds": seconds},
        home=home, expected_project=expected_project, label="wait",
        extra_headers=headers, timeout=float(seconds) + 5.0,
        handle_response=lambda response, record: _checked_wait(response, record, key=key, attachment=attachment))


def _checked_channels(response, record, *, role: str, key: str | None, attachment: str | None) -> dict:
    if response.status != 200:
        raise ValueError(_CHANNELS_ERRORS.get(response.status,
                                              f"The hub refused the channels request (HTTP {response.status})."))
    invalid = False
    try:
        reply = _json_request(_response_bytes(response))
        expected_keys = _CHANNELS_FIELDS | {"joined"} if key is not None else _CHANNELS_FIELDS
        if (not isinstance(reply, dict) or reply.keys() != expected_keys
                or reply["project"] != record["project"] or reply["role"] != role):
            raise ValueError
        roles = reply["roles"]
        if (not isinstance(roles, list) or not roles
                or any(not isinstance(item, str) or not ID_PATTERN.fullmatch(item) for item in roles)
                or len(set(roles)) != len(roles) or role not in roles):
            raise ValueError
        default_channel = reply["default_channel"]
        if default_channel is not None and (not isinstance(default_channel, str)
                                            or not CHANNEL.fullmatch(default_channel)):
            raise ValueError
        channels = reply["channels"]
        if not isinstance(channels, list):
            raise ValueError
        seen = set()
        for entry in channels:
            if (not isinstance(entry, dict) or entry.keys() != {"channel", "held"}
                    or not isinstance(entry["channel"], str) or not CHANNEL.fullmatch(entry["channel"])
                    or type(entry["held"]) is not bool or entry["channel"] in seen):
                raise ValueError
            seen.add(entry["channel"])
        if key is not None:
            joined = reply["joined"]
            if joined is not None and (not isinstance(joined, str)
                                       or not joined.startswith(role + "-")
                                       or not CHANNEL.fullmatch(joined[len(role) + 1:])):
                raise ValueError
        serialized = json.dumps(reply)
        if (record["credential"] in serialized
                or (key is not None and key in serialized)
                or (attachment is not None and attachment in serialized)):
            raise ValueError
    except (ValueError, TypeError, KeyError):
        invalid = True
    if invalid:
        raise ValueError("Invalid channels response from the paired hub")
    return reply


def remote_channels(hub_id, *, role: str, key: str | None = None, attachment: str | None = None,
                    home=None, expected_project=None) -> dict:
    """List channel availability and public base-role roster over POST /v1/channels.

    Bearer-only when key is None; with key, sends X-Huddle-Seat-Key (and optional X-Huddle-Attachment)
    and returns read-only `joined` ownership.
    """
    if not isinstance(role, str) or not ID_PATTERN.fullmatch(role):
        raise ValueError("Invalid role for remote channels")
    if key is None:
        if attachment is not None:
            raise ValueError("attachment requires key for remote channels")
        extra_headers = None
    else:
        extra_headers = _seat_headers(key, attachment)
    return _post_pinned(
        hub_id, "/v1/channels", {"role": role}, home=home, expected_project=expected_project, label="channels",
        extra_headers=extra_headers,
        handle_response=lambda response, record: _checked_channels(
            response, record, role=role, key=key, attachment=attachment))


def _public_hub_view(hub_id, operation, fields, validate, home, expected_project):
    def handle(response, record):
        if response.status == 404:
            return None  # An earlier v1 hub has no optional roster/capabilities route.
        if response.status != 200:
            raise ValueError(f"The hub refused the {operation} request (HTTP {response.status}).")
        try:
            result = _json_request(_response_bytes(response))
            if (not isinstance(result, dict) or result.get("project") != record["project"]
                    or record["credential"] in json.dumps(result) or not validate(result)):
                raise ValueError
        except (ValueError, KeyError, TypeError, OverflowError, RecursionError):
            raise ValueError(f"Invalid {operation} response from the paired hub") from None
        return result

    return _post_pinned(hub_id, "/v1/" + operation, fields, home=home, expected_project=expected_project,
                        label=operation, handle_response=handle)


def remote_roster(hub_id, *, limit=100, offset=0, home=None, expected_project=None):
    """Read one page of channel seats for the grant. None means the hub predates the roster endpoint."""
    if type(limit) is not int or not 1 <= limit <= 200 or type(offset) is not int or not 0 <= offset <= 1000000:
        raise ValueError("invalid roster limit or offset")

    def valid(page):
        if (page.keys() != {"project", "seats", "has_more"} or type(page["has_more"]) is not bool
                or not isinstance(page["seats"], list) or len(page["seats"]) > limit
                or page["has_more"] and len(page["seats"]) != limit):
            return False
        seen = set()
        fields = {"identity", "agent", "channel", "held", "held_by_you", "open", "last_activity", "machine_name"}
        for seat in page["seats"]:
            if not isinstance(seat, dict) or seat.keys() != fields:
                return False
            activity, machine = seat["last_activity"], seat["machine_name"]
            if (not ID_PATTERN.fullmatch(seat["agent"]) or not CHANNEL.fullmatch(seat["channel"])
                    or seat["identity"] != seat["agent"] + "-" + seat["channel"] or seat["identity"] in seen
                    or type(seat["held"]) is not bool or type(seat["held_by_you"]) is not bool
                    or type(seat["open"]) is not int or seat["open"] < 0
                    or activity is not None and (type(activity) not in (int, float) or not math.isfinite(activity))
                    or machine is not None and (not seat["held"] or not ID_PATTERN.fullmatch(machine))
                    or seat["held_by_you"] and machine is None):
                return False
            seen.add(seat["identity"])
        return True

    return _public_hub_view(hub_id, "roster", {"limit": limit, "offset": offset}, valid, home, expected_project)


def remote_capabilities(hub_id, *, home=None, expected_project=None):
    """Read the authenticated hub's protocol, transports and operations. None on an older v1 hub."""
    def valid(caps):
        if (caps.keys() != {"project", "protocol", "server_version", "transports", "seat_ownership_by_transport",
                            "network_operations", "send_allowed"} or type(caps["protocol"]) is not int
                or caps["protocol"] != 1 or type(caps["send_allowed"]) is not bool
                or len(caps["server_version"]) > 64
                or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:[-+.][0-9A-Za-z.+-]+)?", caps["server_version"])):
            return False
        for names in (caps["transports"], caps["network_operations"]):
            if (not isinstance(names, list) or not names or not all(ID_PATTERN.fullmatch(n) for n in names)
                    or len(set(names)) != len(names)):
                return False
        ownership = caps["seat_ownership_by_transport"]
        return (isinstance(ownership, dict) and set(ownership) == set(caps["transports"])
                and all(isinstance(v, str) and 0 < len(v) <= 64 and v.isprintable() for v in ownership.values()))

    return _public_hub_view(hub_id, "capabilities", {}, valid, home, expected_project)
