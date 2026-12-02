"""Pairing a machine with a hub (0.7.0): the invite code and the pairing proofs.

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
"""
from __future__ import annotations

import hashlib
import hmac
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
