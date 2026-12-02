"""Client side of version 1 pairing. The caller owns presentation and private storage."""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass, field
from http.client import HTTPException, HTTPSConnection, HTTPResponse
import json
import re
import ssl

from . import pairing, tlspin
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


def remote_status(hub_id, *, home=None, expected_project=None) -> dict:
    """Read current hub status. Every address must pass TLS verification and exact DER comparison before HTTP."""
    from .clientconf import load_saved_pairing
    saved = load_saved_pairing(hub_id, home=home)
    if expected_project is not None and saved.record["project"] != expected_project:
        raise ValueError("Workspace project differs from the saved pairing. No credential sent.")
    context = tlspin.pinned_context(saved.peer_der)
    for address in saved.record["addresses"]:
        host, port = pairing.parse_address(address)
        with closing(HTTPSConnection(host, port, context=context, timeout=5)) as conn:
            conn.auto_open = 0
            try:
                conn.connect()
                tlspin.check_pin(conn.sock, saved.peer_der)
            except ssl.SSLCertVerificationError:
                raise ValueError("Hub certificate mismatch. No credential sent.") from None
            except (OSError, HTTPException):
                continue
            try:
                conn.request("POST", "/v1/hello", body=b"{}", headers={
                    "Authorization": "Bearer " + saved.record["credential"], "Content-Type": "application/json",
                    "X-Huddle-Protocol": "1", "Connection": "close"})
                with closing(conn.getresponse()) as response:
                    if response.status != 200:
                        raise ValueError(f"The hub refused the status request (HTTP {response.status}).")
                    return _checked_status(response, saved.record)
            except (OSError, HTTPException):
                raise ValueError("Could not read the status response from the paired hub.") from None
    raise ValueError("Hub unreachable. No credential sent.")
