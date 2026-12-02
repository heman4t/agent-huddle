"""The hub's TLS certificate (0.7.0) and the TLS 1.3 contexts that pin it.

The hub presents a self-signed Ed25519 certificate, and a client trusts it by its exact DER bytes, the pin: there is
no CA and no hostname check. OpenSSL does all of TLS. The only crypto here is Ed25519 key generation and the one
self-signature, made once, locally, when a hub's certificate is created. It follows the reference arithmetic of
RFC 8032, which is not constant time, so it never runs while serving. The seed comes from `secrets`.

The certificate (RFC 5280, RFC 8410) is a pure function of the seed: version 3, a serial from the public key's hash,
CN "agent-huddle hub" as issuer and subject, and valid from 1970 to 9999, RFC 5280's "no well-defined expiration
date", so no clock skew or expiry can break a pin. Its extensions say: not a CA, digital signatures only, server
authentication. It names no address, because the pin, not a name, authenticates the hub.

A pinned client trusts that one certificate and nothing else, needs TLS 1.3, and accepts a partial chain, so that
OpenSSL 1.1.1 also trusts the self-signed leaf by exact match. The pairing client reads whatever certificate the hub
shows, which the pairing proofs then bind. check_pin compares the certificate after every handshake, before the first
byte is sent.
"""
from __future__ import annotations

import base64
import hashlib
import os
import secrets
import ssl

SEED_SIZE = 32
COMMON_NAME = "agent-huddle hub"

# RFC 8032 section 5.1, Table 1.
_P = 2**255 - 19
_L = 2**252 + 27742317777372353535851937790883648493
_D = -121665 * pow(121666, -1, _P) % _P
_BX = 15112221349535400772501151409588531511454012693041857206046113283949847762202
_BY = 46316835694926478169428394003475163141307993866256225615783033603165251855960
_BASE = (_BX, _BY, 1, _BX * _BY % _P)  # extended coordinates (X, Y, Z, T), section 5.1.4
_NEUTRAL = (0, 1, 1, 0)

_SEED = "an Ed25519 seed is 32 bytes"
_MESSAGE = "a message to sign is bytes"
_PIN = "a pin is the DER of one certificate"
_CERTIFICATE_FILE = "a certificate file holds a PEM certificate"
_NOT_PINNED = "the hub showed a certificate other than the pinned one"
_NO_CERTIFICATE = "the hub showed no certificate"
_ENCRYPTED_KEY = "the hub's key file is encrypted, and the hub cannot type a password"
_BEGIN, _END = "-----BEGIN CERTIFICATE-----", "-----END CERTIFICATE-----"


def public_key(seed: bytes) -> bytes:
    """RFC 8032 section 5.1.5: the 32-byte public key of a 32-byte seed."""
    scalar, _ = _expand(seed)
    return _encode(_multiply(scalar, _BASE))


def sign(seed: bytes, message: bytes) -> bytes:
    """RFC 8032 section 5.1.6: the 64-byte Ed25519 signature R || S of a message."""
    scalar, prefix = _expand(seed)
    if type(message) is not bytes:
        raise ValueError(_MESSAGE)
    public = _encode(_multiply(scalar, _BASE))
    r = int.from_bytes(hashlib.sha512(prefix + message).digest(), "little") % _L
    encoded_r = _encode(_multiply(r, _BASE))
    k = int.from_bytes(hashlib.sha512(encoded_r + public + message).digest(), "little") % _L
    return encoded_r + ((r + k * scalar) % _L).to_bytes(32, "little")


def _check_seed(seed: bytes) -> None:
    if type(seed) is not bytes or len(seed) != SEED_SIZE:
        raise ValueError(_SEED)


def _expand(seed: bytes) -> tuple[int, bytes]:
    """Section 5.1.5 steps 1 to 3: the pruned secret scalar and the prefix, from SHA-512 of the seed."""
    _check_seed(seed)
    digest = hashlib.sha512(seed).digest()
    scalar = int.from_bytes(digest[:32], "little") & ((1 << 254) - 8)  # clear bits 0-2, 254 and 255
    return scalar | 1 << 254, digest[32:]


def _add(p: tuple, q: tuple) -> tuple:
    """Section 5.1.4: complete addition in extended coordinates, which also doubles a point."""
    x1, y1, z1, t1 = p
    x2, y2, z2, t2 = q
    a = (y1 - x1) * (y2 - x2) % _P
    b = (y1 + x1) * (y2 + x2) % _P
    c = t1 * 2 * _D * t2 % _P
    d = z1 * 2 * z2 % _P
    e, f, g, h = b - a, d - c, d + c, b + a
    return e * f % _P, g * h % _P, f * g % _P, e * h % _P


def _multiply(scalar: int, point: tuple) -> tuple:
    """[scalar]point by double and add. Not constant time: it runs once, locally, when a certificate is made."""
    result = _NEUTRAL
    while scalar:
        if scalar & 1:
            result = _add(result, point)
        point = _add(point, point)
        scalar >>= 1
    return result


def _encode(point: tuple) -> bytes:
    """Section 5.1.2: y as 32 little-endian bytes, with the low bit of x in the top bit."""
    x, y, z, _ = point
    inverse = pow(z, -1, _P)
    x, y = x * inverse % _P, y * inverse % _P
    return (y | (x & 1) << 255).to_bytes(32, "little")


def _der(tag: int, value: bytes) -> bytes:
    """One DER element (X.690): the tag, the length in its shortest form, the value."""
    if len(value) < 0x80:
        return bytes([tag, len(value)]) + value
    size = len(value).to_bytes((len(value).bit_length() + 7) // 8, "big")
    return bytes([tag, 0x80 | len(size)]) + size + value


def _sequence(*parts: bytes) -> bytes:
    return _der(0x30, b"".join(parts))


def _integer(value: int) -> bytes:
    """A non-negative INTEGER in its minimal form, with a leading zero byte only when the sign bit needs one."""
    return _der(0x02, value.to_bytes(value.bit_length() // 8 + 1, "big"))


_ED25519 = _sequence(bytes.fromhex("06032b6570"))  # id-Ed25519 (1.3.101.112), no parameters: RFC 8410 section 3
_NAME = _sequence(_der(0x31, _sequence(bytes.fromhex("0603550403"), _der(0x0C, COMMON_NAME.encode("ascii")))))
_VALIDITY = _sequence(_der(0x17, b"700101000000Z"), _der(0x18, b"99991231235959Z"))
_CRITICAL = _der(0x01, b"\xff")
_EXTENSIONS = _der(0xA3, _sequence(
    _sequence(bytes.fromhex("0603551d13"), _CRITICAL, _der(0x04, _sequence())),  # basicConstraints: not a CA
    _sequence(bytes.fromhex("0603551d0f"), _CRITICAL, _der(0x04, _der(0x03, b"\x07\x80"))),  # keyUsage: signatures
    _sequence(bytes.fromhex("0603551d25"), _der(0x04, _sequence(bytes.fromhex("06082b06010505070301")))),  # serverAuth
))


def certificate(seed: bytes) -> bytes:
    """The hub's self-signed certificate for a seed, in DER. The same seed always gives the same bytes."""
    public = public_key(seed)
    serial = int.from_bytes(hashlib.sha256(public).digest()[:16], "big") >> 1  # 127 bits, so always positive
    tbs = _sequence(_der(0xA0, _integer(2)), _integer(serial), _ED25519, _NAME, _VALIDITY, _NAME,
                    _sequence(_ED25519, _der(0x03, b"\x00" + public)), _EXTENSIONS)
    return _sequence(tbs, _ED25519, _der(0x03, b"\x00" + sign(seed, tbs)))


def private_key(seed: bytes) -> bytes:
    """The seed as a PKCS #8 private key in DER: RFC 8410 section 7, without the optional public key."""
    _check_seed(seed)
    return _sequence(_integer(0), _ED25519, _der(0x04, _der(0x04, seed)))


def create(cert_file, key_file) -> bytes:
    """Make a new hub identity: a seed from `secrets`, then its key and its certificate, each written for this user
    only. Neither file may exist already, and a failure leaves neither behind. Returns the certificate's DER."""
    seed = secrets.token_bytes(SEED_SIZE)
    der = certificate(seed)
    key = base64.b64encode(private_key(seed)).decode("ascii")  # 48 bytes: one line of 64 characters
    _write_new(key_file, f"-----BEGIN PRIVATE KEY-----\n{key}\n-----END PRIVATE KEY-----\n")
    try:
        _write_new(cert_file, ssl.DER_cert_to_PEM_cert(der))
    except BaseException:
        os.unlink(key_file)
        raise
    return der


def _write_new(path, text: str) -> None:
    """Create path for this user only, refusing any existing file or link, and write text to it."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(text.encode("ascii"))
    except BaseException:
        os.unlink(path)
        raise


def load_certificate(cert_file) -> bytes:
    """The DER of the first certificate in a PEM file: the one a hub presents, and so the one a client pins."""
    with open(cert_file, "rb") as handle:
        raw = handle.read()
    der = None
    if raw.isascii():
        text = raw.decode("ascii")
        begin = text.find(_BEGIN)
        end = text.find(_END, begin + len(_BEGIN))
        if begin >= 0 and end >= 0:
            der = _base64(text[begin + len(_BEGIN):end])
    if der is None or not _trusts_exactly(_client_context(), der):
        raise ValueError(_CERTIFICATE_FILE)
    return der


def _base64(text: str) -> bytes | None:
    try:
        return base64.b64decode("".join(text.split()), validate=True)
    except ValueError:
        return None  # its message would quote the text, so the caller raises its own


def server_context(cert_file, key_file) -> ssl.SSLContext:
    """The hub's TLS 1.3 server context. OpenSSL refuses a key that is not the certificate's (KEY_VALUES_MISMATCH)."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.load_cert_chain(cert_file, key_file, password=_no_password)
    return context


def _no_password():
    raise ValueError(_ENCRYPTED_KEY)  # OpenSSL would otherwise ask the terminal, and a service has none


def pinned_context(der: bytes) -> ssl.SSLContext:
    """A TLS 1.3 client context that trusts the one certificate der and nothing else, not even the system's CAs."""
    context = _client_context()
    if not _trusts_exactly(context, der):
        raise ValueError(_PIN)
    context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN  # trust the self-signed leaf by exact match
    return context


def pairing_context() -> ssl.SSLContext:
    """The client context for the pairing connection alone: it reads any certificate, and the proofs bind it."""
    context = _client_context()
    context.verify_mode = ssl.CERT_NONE
    return context


def _client_context() -> ssl.SSLContext:
    # Not create_default_context: it also writes the session keys to the file $SSLKEYLOGFILE names.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)  # verifies by default and loads no system certificates
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.check_hostname = False  # the pin, not a name, authenticates the hub
    return context


def _trusts_exactly(context: ssl.SSLContext, der: bytes) -> bool:
    """Load der as the context's only trusted certificate; False unless it is exactly one certificate."""
    if type(der) is not bytes or len(der) < 2 or der[0] != 0x30:
        return False
    size, start = der[1], 2
    if size & 0x80:  # a long-form length
        start += size & 0x7F
        size = int.from_bytes(der[2:start], "big")
    if start + size != len(der):  # trailing bytes, or a second certificate
        return False
    try:
        # As PEM: Python 3.10 reads OpenSSL 3's end of DER input as an error (ASN1 NOT_ENOUGH_DATA).
        context.load_verify_locations(cadata=ssl.DER_cert_to_PEM_cert(der))
    except ssl.SSLError:
        return False
    return True


def peer_certificate(tls_socket: ssl.SSLSocket) -> bytes:
    """The DER certificate the peer showed in this connection's handshake."""
    der = tls_socket.getpeercert(binary_form=True)
    if not der:
        raise _refusal(_NO_CERTIFICATE)
    return der


def check_pin(tls_socket: ssl.SSLSocket, der: bytes) -> None:
    """Refuse a connection whose peer did not show exactly the pinned certificate. Run it after every handshake,
    before the first byte is sent."""
    if peer_certificate(tls_socket) != der:
        raise _refusal(_NOT_PINNED)


def _refusal(message: str) -> ssl.SSLCertVerificationError:
    # The error number OpenSSL's own verification failures carry. With a message alone, str() would show the tuple.
    return ssl.SSLCertVerificationError(ssl.SSL_ERROR_SSL, message)
