"""Pairing a machine with a hub (0.7.0): the invite code, the pairing proofs and the join line.

A code has 16 Crockford base32 characters (80 bits), drawn from `secrets`, and is shown in four groups of four.

A typed code is read as Crockford reads it: either case, hyphens ignored, O as 0, and I or L as 1. Spaces are
ignored too. Everything else is refused, U and line endings included. The ASCII check comes before any case
folding, so no non-ASCII lookalike can fold into the alphabet. A code is a secret, so every error is one of three
fixed messages.

The proofs (version 1). Both sides derive one key from the canonical code: K = HMAC-SHA256(code, KEY_LABEL), the
raw 32 bytes. The pin is the SHA-256 of the DER certificate the client sees on its pairing connection, and the
client sends a fresh 32-byte nonce. The client proves K over the pin and nonce, so a hub that computes the proof
with its own certificate's pin catches a relay that showed the client another certificate. The hub proves K over
the same pin and nonce and the SHA-256 of the credential it returns, so a hub without the invite key cannot hand out
a credential.
Inside a message every 32-byte value is 64 lowercase hex characters, and from_hex reads that form and no other.
Proofs are compared with hmac.compare_digest. An error never repeats a key, pin, nonce, proof or credential: each
is one of four fixed messages.

The join line (version 1) is what the hub prints for an invite and the joining machine reads:
"ah1:" + host:port[,host:port...] + ":" + code [+ ":sha256=" + the pin in 64 lowercase hex]. It lists 1 to
MAX_ADDRESSES addresses in the order the client tries them. An address, port and pin each have one spelling, which
join_line writes: IPv4 as four decimal octets, IPv6 in brackets in lower-case compressed form, a host name as
lower-case LDH labels, a port with no leading zero, a pin in lowercase hex. The code is read as Crockford reads it,
in either case with hyphens and aliases, and join_line prints it in four upper-case groups; spaces are allowed in a
bare code only.
A host that a resolver would read as IPv4 (a last label of digits, or of 0x and hex digits) must be a real IPv4
address. 0.0.0.0 and :: are refused, and so are IPv6 zone IDs, link-local and IPv4-mapped addresses. A line is
printable ASCII with no spaces. No error repeats any part of a line, or chains an error that does, because a
misplaced field can put the code where an address belongs, and a JoinLine's repr leaves the code out.
"""
from __future__ import annotations

import dataclasses
import hashlib
import hmac
import ipaddress
import secrets

ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"  # Crockford base32: no I, L, O or U
LENGTH = 16  # 80 bits
_READ_AS = {"O": "0", "I": "1", "L": "1"}
_IGNORED = " -"

KEY_LABEL = b"agent-huddle pairing v1"
SIZE = 32  # bytes in a key, pin, nonce and proof
_CLIENT_LABEL = b"ah-pair-v1|client|"
_SERVER_LABEL = b"ah-pair-v1|server|"
_HEX_DIGITS = frozenset("0123456789abcdef")

JOIN_PREFIX = "ah1:"
PIN_FIELD = "sha256="
MAX_ADDRESSES = 8
_LINE_CHARACTERS = frozenset(map(chr, range(0x21, 0x7F)))  # printable ASCII, no space
_DIGITS = frozenset("0123456789")
_LDH = frozenset("abcdefghijklmnopqrstuvwxyz0123456789-")
_IPV6_CHARACTERS = frozenset("0123456789abcdef:")
_LINE_TEXT = "a join line is printable ASCII text with no spaces"
_LINE_PREFIX = f"a join line starts with {JOIN_PREFIX}"
_COUNT = f"a join line lists 1 to {MAX_ADDRESSES} addresses, separated by commas"
_DUPLICATE = "a join line lists each address once"
_ADDRESS = "an address is host:port, with an IPv6 host in brackets"
_PORT = "a port is a number from 1 to 65535, with no sign or leading zero"
_HOST = "a host is an IPv4 address, an IPv6 address in brackets, or a lower-case host name"
_IPV6 = "an IPv6 address is lower case and compressed, with no zone ID, and neither link-local nor IPv4-mapped"
_WILDCARD = "a hub address is never 0.0.0.0 or ::"
_CODE_TEXT = "a pairing code is text"


def new_code() -> str:
    """A fresh code in canonical form: LENGTH characters of ALPHABET and no separators."""
    return "".join(secrets.choice(ALPHABET) for _ in range(LENGTH))


def normalize(text: str) -> str:
    """The canonical form of a typed code: LENGTH characters of ALPHABET.

    Any other text raises ValueError with a fixed message. A caller that reads a line removes its line ending first,
    and nothing more: str.strip() would also drop non-ASCII spaces, which are refused here.
    """
    if not text.isascii():
        raise ValueError("a pairing code uses only ASCII characters")
    canonical = []
    for character in text.upper():
        if character in _IGNORED:
            continue
        character = _READ_AS.get(character, character)
        if character not in ALPHABET:
            raise ValueError("a pairing code uses only 0-9, A-Z except U, spaces and hyphens")
        canonical.append(character)
    if len(canonical) != LENGTH:
        raise ValueError(f"a pairing code has {LENGTH} characters, not counting spaces and hyphens")
    return "".join(canonical)


def grouped(code: str) -> str:
    """A code as it is shown and typed: four groups of four, joined by hyphens."""
    canonical = normalize(code)
    return "-".join(canonical[i:i + 4] for i in range(0, LENGTH, 4))


def invite_key(code: str) -> bytes:
    """K, the raw 32-byte key both sides derive from the canonical form of a typed code."""
    return hmac.new(normalize(code).encode("ascii"), KEY_LABEL, hashlib.sha256).digest()


def fingerprint(der: bytes) -> bytes:
    """The pin of a certificate: the SHA-256 of its DER bytes."""
    if type(der) is not bytes or not der:
        raise ValueError("a certificate is non-empty DER bytes")
    return hashlib.sha256(der).digest()


def new_nonce() -> bytes:
    return secrets.token_bytes(SIZE)


def client_message(fp: bytes, nonce: bytes) -> bytes:
    """What the client proof covers: the label, the pin and the nonce, 147 ASCII bytes."""
    return _CLIENT_LABEL + _hex(fp) + b"|" + _hex(nonce)


def server_message(fp: bytes, nonce: bytes, credential: str) -> bytes:
    """What the server proof covers: the label, the pin, the nonce and the credential's SHA-256, 212 ASCII bytes."""
    credential_sha256 = hashlib.sha256(_credential(credential)).hexdigest().encode("ascii")
    return _SERVER_LABEL + _hex(fp) + b"|" + _hex(nonce) + b"|" + credential_sha256


def client_proof(key: bytes, fp: bytes, nonce: bytes) -> bytes:
    return hmac.new(_raw(key), client_message(fp, nonce), hashlib.sha256).digest()


def server_proof(key: bytes, fp: bytes, nonce: bytes, credential: str) -> bytes:
    return hmac.new(_raw(key), server_message(fp, nonce, credential), hashlib.sha256).digest()


def from_hex(text: str) -> bytes:
    """A 32-byte value from exactly 64 lowercase hex characters. Upper case, whitespace and line endings are refused."""
    if type(text) is not str or len(text) != 2 * SIZE or not _HEX_DIGITS.issuperset(text):
        raise ValueError(f"a pairing value is {2 * SIZE} lowercase hex characters")
    return bytes.fromhex(text)


def proof_matches(expected: bytes, received: bytes) -> bool:
    """Whether a received proof is the expected one, compared in constant time."""
    return hmac.compare_digest(_raw(expected), _raw(received))


def short_key(fp: bytes) -> str:
    """The first 64 bits of a pin, in four groups of four hex digits: what a person compares by eye."""
    digits = _hex(fp)[:16].decode("ascii")
    return "-".join(digits[i:i + 4] for i in range(0, 16, 4))


def _raw(value: bytes) -> bytes:
    if type(value) is not bytes or len(value) != SIZE:
        raise ValueError(f"a pairing key, pin, nonce or proof is {SIZE} bytes")
    return value


def _hex(value: bytes) -> bytes:
    return _raw(value).hex().encode("ascii")


def _credential(credential: str) -> bytes:
    if type(credential) is not str or not credential or not credential.isascii():
        raise ValueError("a pairing credential is non-empty ASCII text")
    return credential.encode("ascii")


@dataclasses.dataclass(frozen=True)
class JoinLine:
    """A parsed join line. The code is canonical, and the repr leaves it out because it is a secret."""

    addresses: tuple[tuple[str, int], ...]
    code: str = dataclasses.field(repr=False)
    pin: bytes | None = None


def parse_join_line(line: str) -> JoinLine:
    """Read a join line. The pin, then the code, are the last ":" fields: only a bracketed IPv6 host holds ":"."""
    if type(line) is not str or not _LINE_CHARACTERS.issuperset(line):
        raise ValueError(_LINE_TEXT)
    if not line.startswith(JOIN_PREFIX):
        raise ValueError(_LINE_PREFIX)
    head, _, last = line[len(JOIN_PREFIX):].rpartition(":")
    pin = None
    if last.startswith(PIN_FIELD):
        pin = from_hex(last[len(PIN_FIELD):])
        head, _, last = head.rpartition(":")
    items = head.split(",")
    if len(items) > MAX_ADDRESSES:
        raise ValueError(_COUNT)
    addresses = tuple(parse_address(item) for item in items)
    if len(set(addresses)) != len(addresses):
        raise ValueError(_DUPLICATE)
    return JoinLine(addresses, normalize(last), pin)


def join_line(addresses: tuple[tuple[str, int], ...], code: str, pin: bytes | None = None) -> str:
    """A join line from (host, port) pairs in the order the client tries them: the inverse of parse_join_line."""
    if type(addresses) is not tuple or not 0 < len(addresses) <= MAX_ADDRESSES:
        raise ValueError(_COUNT)
    texts = []
    for address in addresses:
        if type(address) is not tuple or len(address) != 2:
            raise ValueError(_ADDRESS)
        texts.append(format_address(*address))
    if len(set(texts)) != len(texts):
        raise ValueError(_DUPLICATE)
    if type(code) is not str:
        raise ValueError(_CODE_TEXT)
    line = JOIN_PREFIX + ",".join(texts) + ":" + grouped(code)
    if pin is not None:
        line += ":" + PIN_FIELD + _hex(pin).decode("ascii")
    return line


def parse_address(text: str) -> tuple[str, int]:
    """Read one host:port. An IPv6 host is written in brackets and comes back without them."""
    if type(text) is not str:
        raise ValueError(_ADDRESS)
    if text.startswith("["):
        host, bracket, port = text[1:].partition("]:")
        if not bracket:
            raise ValueError(_ADDRESS)
        _check_ipv6(host)
    else:
        host, colon, port = text.rpartition(":")
        if not colon:
            raise ValueError(_ADDRESS)
        _check_host(host)
    return host, _port(port)


def format_address(host: str, port: int) -> str:
    """One host:port as a join line writes it: the inverse of parse_address, refusing what it refuses."""
    if type(host) is not str:
        raise ValueError(_HOST)
    if ":" in host:
        _check_ipv6(host)
        text = f"[{host}]"
    else:
        _check_host(host)
        text = host
    if type(port) is not int or not 0 < port <= 65535:
        raise ValueError(_PORT)
    return f"{text}:{port}"


def _check_host(host: str) -> None:
    """An IPv4 address or a lower-case LDH host name. WHATWG reads a name ending in a number as IPv4, and so do
    resolvers (0x7f000001 reaches 127.0.0.1), so such a name must be a real IPv4 address."""
    last = host.rpartition(".")[2]
    if last and (_DIGITS.issuperset(last) or (last.startswith("0x") and _HEX_DIGITS.issuperset(last[2:]))):
        try:
            address = ipaddress.IPv4Address(host)  # four ASCII decimal octets; leading zeros refused
        except ValueError:
            address = None  # its message quotes the host, so the refusal is raised outside, chaining nothing
        if address is None:
            raise ValueError(_HOST)
        if address.is_unspecified:
            raise ValueError(_WILDCARD)
        return
    if len(host) > 253 or not all(_is_label(label) for label in host.split(".")):
        raise ValueError(_HOST)


def _is_label(label: str) -> bool:
    return 0 < len(label) <= 63 and _LDH.issuperset(label) and label[0] != "-" and label[-1] != "-"


def _check_ipv6(host: str) -> None:
    """The one spelling ipaddress gives, so no upper case, zone ID (%) or dotted IPv4 tail. Python 3.10 and 3.11
    spell an IPv4-mapped address differently, and a link-local one needs a zone, so both are refused."""
    if not _IPV6_CHARACTERS.issuperset(host):
        raise ValueError(_IPV6)
    try:
        address = ipaddress.IPv6Address(host)
    except ValueError:
        address = None  # as for IPv4: never chained to the refusal
    if address is None or address.compressed != host or address.ipv4_mapped is not None or address.is_link_local:
        raise ValueError(_IPV6)
    if address.is_unspecified:
        raise ValueError(_WILDCARD)


def _port(text: str) -> int:
    if not 0 < len(text) <= 5 or not _DIGITS.issuperset(text) or text[0] == "0" or int(text) > 65535:
        raise ValueError(_PORT)
    return int(text)
