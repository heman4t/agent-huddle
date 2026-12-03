"""Client side of version 1 pairing. The caller owns presentation and private storage."""
from __future__ import annotations

from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass, field
from http.client import HTTPException, HTTPSConnection, HTTPResponse
import json
import math
import re
import ssl

from . import pairing, tlspin
from .channels import CHANNEL
from .cli import DEFAULT_KIND, ID_PATTERN, KINDS
from .grants import grant_fields
from .netapi import MAX_FRAME, _json_request


class PairingError(ValueError):
    """A pairing failure safe to report to the owner."""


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
_RECIPIENT_SEATS = frozenset({"held", "vacant", "not_a_seat"})
_SEND_FIELDS = frozenset({"message_id", "state", "kind", "recipient", "recipient_seat",
                          "created_at", "updated_at", "expires_at"})
_INBOX_ITEM_FIELDS = frozenset({"message_id", "sender", "state", "kind", "created_at", "expires_at", "from_machine"})
_SHOW_FIELDS = frozenset({"project", "message_id", "sender", "recipient", "reply_to", "body", "created_at",
                          "expires_at", "state", "updated_at", "kind", "expired", "from_machine"})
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
_ACK_STATES = frozenset({"received", "running", "completed", "failed"})
_ACK_ERRORS = {
    400: ("The hub refused the acknowledgement (HTTP 400): states only move forward, and a request is completed "
          "by sending its answer with reply_to and complete."),
    401: "The hub refused the ack authentication (HTTP 401).",
    403: "The hub refused the ack request for this seat or grant (HTTP 403).",
    404: "Message unavailable (HTTP 404).",
    503: "The hub is temporarily busy (HTTP 503); repeating the same acknowledgement is harmless.",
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
                 label: str, handle_response, extra_headers: dict[str, str] | None = None):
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
    for address in saved.record["addresses"]:
        host, port = pairing.parse_address(address)
        with closing(HTTPSConnection(host, port, context=context, timeout=5)) as conn:
            conn.auto_open = 0
            cert_mismatch = False
            try:
                conn.connect()
                tlspin.check_pin(conn.sock, saved.peer_der)
            except ssl.SSLCertVerificationError:
                cert_mismatch = True
            except (OSError, HTTPException):
                continue
            if cert_mismatch:
                raise ValueError("Hub certificate mismatch. No credential sent.")
            lost = False
            try:
                conn.request("POST", path, body=body, headers=headers)
                with closing(conn.getresponse()) as response:
                    return handle_response(response, saved.record)
            except (OSError, HTTPException):
                lost = True
            if lost:
                raise ValueError(f"Could not read the {label} response from the paired hub.")
    raise ValueError("Hub unreachable. No credential sent.")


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
        raise ValueError(_JOIN_ERRORS.get(response.status,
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
                routes: Sequence[str] | None = None, home=None, expected_project=None) -> dict:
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
                complete: bool = False, home=None, expected_project=None) -> dict:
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
        extra_headers={"X-Huddle-Seat-Key": key},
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
        for item in reply["messages"]:
            if (not isinstance(item, dict) or item.keys() != _INBOX_ITEM_FIELDS
                    or not isinstance(item["message_id"], str) or not ID_PATTERN.fullmatch(item["message_id"])
                    or not isinstance(item["sender"], str) or not ID_PATTERN.fullmatch(item["sender"])
                    or not isinstance(item["state"], str) or item["state"] not in _MSG_STATES
                    or not isinstance(item["kind"], str) or item["kind"] not in KINDS
                    or not _finite_number(item["created_at"]) or not _finite_number(item["expires_at"])
                    or item["expires_at"] < item["created_at"]
                    or not _valid_from_machine(item["from_machine"])):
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
                 home=None, expected_project=None) -> dict:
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
        extra_headers={"X-Huddle-Seat-Key": key},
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


def remote_show(hub_id, *, key: str, agent: str, message_id: str, home=None, expected_project=None) -> dict:
    """Read one message addressed to a held remote seat over POST /v1/show."""
    _require_seat_key(key, "show")
    if not isinstance(agent, str) or not ID_PATTERN.fullmatch(agent):
        raise ValueError("Invalid agent for remote show")
    if not isinstance(message_id, str) or not ID_PATTERN.fullmatch(message_id):
        raise ValueError("Invalid message_id for remote show")
    payload = {"agent": agent, "id": message_id}
    return _post_pinned(
        hub_id, "/v1/show", payload, home=home, expected_project=expected_project, label="show",
        extra_headers={"X-Huddle-Seat-Key": key},
        handle_response=lambda response, record: _checked_show(
            response, record, key=key, agent=agent, message_id=message_id))


def _checked_ack(response, *, message_id: str, state: str) -> dict:
    """Accept only the exact receipt of the step asked for, so nothing else can come back through it."""
    if response.status != 200:
        raise ValueError(_ACK_ERRORS.get(response.status, f"The hub refused the ack request (HTTP {response.status})."))
    receipt = {"message_id": message_id, "state": state}
    try:
        valid = _json_request(_response_bytes(response)) == receipt
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("Invalid ack response from the paired hub")
    return receipt


def remote_ack(hub_id, *, key: str, agent: str, message_id: str, state: str, home=None,
               expected_project=None) -> dict:
    """Record one acknowledgement step for mail addressed to a held remote seat over POST /v1/ack.

    Repeating the step already recorded is harmless, so after a lost response the caller may ask again.
    """
    _require_seat_key(key, "ack")
    if not isinstance(agent, str) or not ID_PATTERN.fullmatch(agent):
        raise ValueError("Invalid agent for remote ack")
    if not isinstance(message_id, str) or not ID_PATTERN.fullmatch(message_id):
        raise ValueError("Invalid message_id for remote ack")
    if not isinstance(state, str) or state not in _ACK_STATES:
        raise ValueError("state must be received, running, completed or failed")
    payload = {"agent": agent, "id": message_id, "state": state}
    return _post_pinned(
        hub_id, "/v1/ack", payload, home=home, expected_project=expected_project, label="ack",
        extra_headers={"X-Huddle-Seat-Key": key},
        handle_response=lambda response, record: _checked_ack(response, message_id=message_id, state=state))
