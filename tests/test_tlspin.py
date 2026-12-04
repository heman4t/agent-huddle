"""The 0.7.0 hub certificate and the TLS contexts that pin it.

- Ed25519 follows RFC 8032; the vectors below are its section 7.1 and RFC 8410 section 10.3, copied from the RFC
  text.
- A certificate is a pure function of its seed. OpenSSL reads it in a loopback TLS 1.3 handshake, and the
  cryptography package, when installed, checks it independently.
- Trust is the pin: a pinned client trusts exactly one certificate and refuses any other, the system's trust and every
  TLS version before 1.3.
"""
import base64
import hashlib
import os
import socket
import ssl
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from agent_huddle import tlspin

try:
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID, SignatureAlgorithmOID
except ImportError:
    x509 = None

RFC8032 = (  # section 7.1, copied from the RFC text: name, secret key, public key, message, signature
    ("1",
     "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60",
     "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a",
     "",
     ("e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46bd25bf5f05"
      "95bbe24655141438e7a100b"),
     ),
    ("2",
     "4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb",
     "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c",
     "72",
     ("92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da085ac1e43e15996e458f3613d0f11d8c387b2eaeb"
      "4302aeeb00d291612bb0c00"),
     ),
    ("3",
     "c5aa8df43f9f837bedb7442f31dcb7b166d38535076f094b85ce3a2e0b4458f7",
     "fc51cd8e6218a1a38da47ed00230f0580816ed13ba3303ac5deb911548908025",
     "af82",
     ("6291d657deec24024827e69c3abe01a30ce548a284743a445e3680d7db5ac3ac18ff9b538d16f290ae67f760984dc6594a7c15e97"
      "16ed28dc027beceea1ec40a"),
     ),
    ("1024",
     "f5e5767cf153319517630f226876b86c8160cc583bc013744c6bf255f5cc0ee5",
     "278117fc144c72340f67d0f2316e8386ceffbf2b2428c9c51fef7c597f1d426e",
     ("08b8b2b733424243760fe426a4b54908632110a66c2f6591eabd3345e3e4eb98fa6e264bf09efe12ee50f8f54e9f77b1e355f6c50"
      "544e23fb1433ddf73be84d879de7c0046dc4996d9e773f4bc9efe5738829adb26c81b37c93a1b270b20329d658675fc6ea534e081"
      "0a4432826bf58c941efb65d57a338bbd2e26640f89ffbc1a858efcb8550ee3a5e1998bd177e93a7363c344fe6b199ee5d02e82d52"
      "2c4feba15452f80288a821a579116ec6dad2b3b310da903401aa62100ab5d1a36553e06203b33890cc9b832f79ef80560ccb9a39c"
      "e767967ed628c6ad573cb116dbefefd75499da96bd68a8a97b928a8bbc103b6621fcde2beca1231d206be6cd9ec7aff6f6c94fcd7"
      "204ed3455c68c83f4a41da4af2b74ef5c53f1d8ac70bdcb7ed185ce81bd84359d44254d95629e9855a94a7c1958d1f8ada5d0532e"
      "d8a5aa3fb2d17ba70eb6248e594e1a2297acbbb39d502f1a8c6eb6f1ce22b3de1a1f40cc24554119a831a9aad6079cad88425de6b"
      "de1a9187ebb6092cf67bf2b13fd65f27088d78b7e883c8759d2c4f5c65adb7553878ad575f9fad878e80a0c9ba63bcbcc2732e694"
      "85bbc9c90bfbd62481d9089beccf80cfe2df16a2cf65bd92dd597b0707e0917af48bbb75fed413d238f5555a7a569d80c3414a8d0"
      "859dc65a46128bab27af87a71314f318c782b23ebfe808b82b0ce26401d2e22f04d83d1255dc51addd3b75a2b1ae0784504df543a"
      "f8969be3ea7082ff7fc9888c144da2af58429ec96031dbcad3dad9af0dcbaaaf268cb8fcffead94f3c7ca495e056a9b47acdb751f"
      "b73e666c6c655ade8297297d07ad1ba5e43f1bca32301651339e22904cc8c42f58c30c04aafdb038dda0847dd988dcda6f3bfd15c"
      "4b4c4525004aa06eeff8ca61783aacec57fb3d1f92b0fe2fd1a85f6724517b65e614ad6808d6f6ee34dff7310fdc82aebfd904b01"
      "e1dc54b2927094b2db68d6f903b68401adebf5a7e08d78ff4ef5d63653a65040cf9bfd4aca7984a74d37145986780fc0b16ac4516"
      "49de6188a7dbdf191f64b5fc5e2ab47b57f7f7276cd419c17a3ca8e1b939ae49e488acba6b965610b5480109c8b17b80e1b7b750d"
      "fc7598d5d5011fd2dcc5600a32ef5b52a1ecc820e308aa342721aac0943bf6686b64b2579376504ccc493d97e6aed3fb0f9cd71a4"
      "3dd497f01f17c0e2cb3797aa2a2f256656168e6c496afc5fb93246f6b1116398a346f1a641f3b041e989f7914f90cc2c7fff35787"
      "6e506b50d334ba77c225bc307ba537152f3f1610e4eafe595f6d9d90d11faa933a15ef1369546868a7f3a45a96768d40fd9d03412"
      "c091c6315cf4fde7cb68606937380db2eaaa707b4c4185c32eddcdd306705e4dc1ffc872eeee475a64dfac86aba41c0618983f874"
      "1c5ef68d3a101e8a3b8cac60c905c15fc910840b94c00a0b9d0"),
     ("0aab4c900501b3e24d7cdf4663326a3a87df5e4843b2cbdb67cbf6e460fec350aa5371b1508f9f4528ecea23c436d94b5e8fcd4f6"
      "81e30a6ac00a9704a188a03"),
     ),
    ("SHA(abc)",
     "833fe62409237b9d62ec77587520911e9a759cec1d19755b7da901b96dca3d42",
     "ec172b93ad5e563bf4932c70e1245034c35467ef2efd4d64ebf819683467e2bf",
     ("ddaf35a193617abacc417349ae20413112e6fa4e89a97ea20a9eeee64b55d39a2192992a274fc1a836ba3c23a3feebbd454d44236"
      "43ce80e2a9ac94fa54ca49f"),
     ("dc2a4459e7369633a52b1bf277839a00201009a3efbf3ecb69bea2186c26b58909351fc9ac90b3ecfdfbc7c66431e0303dca179c1"
      "38ac17ad9bef1177331a704"),
     ),
)
# RFC 8410 section 10.3: a private key, and the public key its second example carries.
RFC8410_SEED = bytes.fromhex("d4ee72dbf913584ad5b6d8f1f769f8ad3afe7c28cbf1d4fbe097a88f44755842")
RFC8410_KEY = "MC4CAQAwBQYDK2VwBCIEINTuctv5E1hK1bbY8fdp+K06/nwoy/HU++CXqI9EdVhC"
RFC8410_PUBLIC = bytes.fromhex("19bf44096984cdfe8541bac167dc3b96c85086aa30b6b6cb0c5c38ad703166e1")

SEED = bytes(range(32))  # synthetic
OTHER_SEED = bytes(range(32, 64))
ED25519 = bytes.fromhex("300506032b6570")  # AlgorithmIdentifier id-Ed25519, no parameters (RFC 8410 section 3)
NAME = bytes.fromhex("301b311930170603550403 0c10") + b"agent-huddle hub"  # CN, UTF8String
EXTENSIONS = bytes.fromhex(
    "a3 35 30 33"
    " 300c 0603551d13 0101ff 0402 3000"  # basicConstraints, critical: not a CA
    " 300e 0603551d0f 0101ff 0404 03020780"  # keyUsage, critical: digitalSignature
    " 3013 0603551d25 040c 300a 06082b06010505070301")  # extKeyUsage: serverAuth


def element(der, offset=0):
    """One DER element: (tag, value, end). Short and long lengths both appear in a certificate."""
    tag, size, start = der[offset], der[offset + 1], offset + 2
    if size & 0x80:
        count = size & 0x7F
        size, start = int.from_bytes(der[start:start + count], "big"), start + count
    return tag, der[start:start + size], start + size


def elements(der):
    """The (tag, value, encoding) of every element in a DER value."""
    found, offset = [], 0
    while offset < len(der):
        tag, value, end = element(der, offset)
        found.append((tag, value, der[offset:end]))
        offset = end
    return found


class Ed25519Tests(unittest.TestCase):
    def test_rfc8032_vectors(self):
        for name, seed, public, message, signature in RFC8032:
            with self.subTest(test=name):
                seed = bytes.fromhex(seed)
                self.assertEqual(tlspin.public_key(seed).hex(), public)
                self.assertEqual(tlspin.sign(seed, bytes.fromhex(message)).hex(), signature)

    def test_rfc8410_private_key(self):
        self.assertEqual(tlspin.private_key(RFC8410_SEED), base64.b64decode(RFC8410_KEY))
        self.assertEqual(tlspin.public_key(RFC8410_SEED), RFC8410_PUBLIC)

    def test_a_seed_is_32_bytes(self):
        for seed in (SEED[:31], SEED + b"\x00", b"", bytearray(SEED), SEED.hex(), None, 7):
            for call, arguments in ((tlspin.public_key, ()), (tlspin.sign, (b"",)), (tlspin.private_key, ()),
                                    (tlspin.certificate, ())):
                with self.subTest(call=call.__name__, seed=ascii(seed)[:20]), self.assertRaises(ValueError) as caught:
                    call(seed, *arguments)
                self.assertEqual(str(caught.exception), "an Ed25519 seed is 32 bytes")
        with self.assertRaises(ValueError):
            tlspin.sign(SEED, "text")


class CertificateTests(unittest.TestCase):
    def test_a_zero_derived_serial_still_yields_a_positive_integer(self):
        with mock.patch.object(tlspin.hashlib, "sha256") as digest:
            digest.return_value.digest.return_value = bytes(32)
            _, body, _ = element(tlspin.certificate(SEED))
        serial = list(elements(element(body)[1]))[1][1]
        self.assertGreater(int.from_bytes(serial, "big", signed=True), 0)

    def test_a_certificate_is_a_pure_function_of_its_seed(self):
        self.assertEqual(tlspin.certificate(SEED), tlspin.certificate(SEED))
        self.assertNotEqual(tlspin.certificate(SEED), tlspin.certificate(OTHER_SEED))

    def test_the_certificate_is_self_signed_over_its_exact_tbs_bytes(self):
        tag, body, end = element(tlspin.certificate(SEED))
        self.assertEqual((tag, end), (0x30, len(tlspin.certificate(SEED))))
        (tbs_tag, _, tbs), (_, _, algorithm), (signature_tag, signature, _) = elements(body)
        self.assertEqual((tbs_tag, algorithm, signature_tag), (0x30, ED25519, 0x03))
        self.assertEqual(signature, b"\x00" + tlspin.sign(SEED, tbs))

    def test_the_certificate_fields(self):
        _, body, _ = element(tlspin.certificate(SEED))
        fields = [encoding for _, _, encoding in elements(element(body)[1])]
        self.assertEqual(len(fields), 8)
        version, serial, algorithm, issuer, validity, subject, key, extensions = fields
        self.assertEqual(version, bytes.fromhex("a003020102"))  # v3
        expected = int.from_bytes(hashlib.sha256(tlspin.public_key(SEED)).digest()[:16], "big") >> 1  # 127 bits
        value = expected.to_bytes(expected.bit_length() // 8 + 1, "big")  # minimal, with no sign byte needed
        self.assertEqual(serial, bytes([0x02, len(value)]) + value)
        self.assertEqual(algorithm, ED25519)
        self.assertEqual((issuer, subject), (NAME, NAME))
        self.assertEqual(validity, b"\x30\x20\x17\x0d700101000000Z\x18\x0f99991231235959Z")
        self.assertEqual(key, bytes.fromhex("302a") + ED25519 + bytes.fromhex("032100") + tlspin.public_key(SEED))
        self.assertEqual(extensions, EXTENSIONS)

    def test_the_serial_is_positive_and_minimal(self):
        # The serial is 127 bits of the key's hash. Seed 96's serial has 120 bits, so DER puts a zero byte before
        # its high bit; seed 201's has 117, so it takes 15 bytes.
        lengths = {}
        for index in (*range(64), 96, 201):
            seed = hashlib.sha256(index.to_bytes(2, "big")).digest()
            serial = elements(element(element(tlspin.certificate(seed))[1])[1])[1]
            expected = int.from_bytes(hashlib.sha256(tlspin.public_key(seed)).digest()[:16], "big") >> 1
            with self.subTest(index=index):
                self.assertEqual(serial[0], 0x02)
                value = serial[1]
                self.assertEqual(int.from_bytes(value, "big"), expected)
                self.assertTrue(0 < expected < 2 ** 127)
                self.assertFalse(value[0] & 0x80)
                self.assertFalse(len(value) > 1 and value[0] == 0 and not value[1] & 0x80)
                lengths[index] = (len(value), value[0])
        self.assertEqual((lengths[96], lengths[201][0]), ((16, 0), 15))


@unittest.skipIf(x509 is None, "the cryptography package is not installed")
class CryptographyCrossCheckTests(unittest.TestCase):
    def test_signatures_match_an_independent_implementation(self):
        for index in range(16):
            seed = hashlib.sha256(b"seed" + bytes([index])).digest()
            message = hashlib.sha512(bytes([index])).digest() * index
            with self.subTest(index=index):
                key = ed25519.Ed25519PrivateKey.from_private_bytes(seed)
                self.assertEqual(tlspin.sign(seed, message), key.sign(message))
                self.assertEqual(tlspin.public_key(seed), key.public_key().public_bytes_raw())

    def test_the_certificate_reads_as_intended(self):
        certificate = x509.load_der_x509_certificate(tlspin.certificate(SEED))
        certificate.public_key().verify(certificate.signature, certificate.tbs_certificate_bytes)
        self.assertEqual(certificate.version, x509.Version.v3)
        self.assertEqual(certificate.signature_algorithm_oid, SignatureAlgorithmOID.ED25519)
        self.assertEqual(certificate.public_key().public_bytes_raw(), tlspin.public_key(SEED))
        self.assertEqual(certificate.subject, certificate.issuer)
        self.assertEqual(certificate.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value, "agent-huddle hub")
        self.assertEqual(certificate.not_valid_before_utc.isoformat(), "1970-01-01T00:00:00+00:00")
        self.assertEqual(certificate.not_valid_after_utc.isoformat(), "9999-12-31T23:59:59+00:00")
        found = {extension.oid: extension for extension in certificate.extensions}
        self.assertEqual(len(found), 3)
        basic = found[x509.BasicConstraints.oid]
        self.assertTrue(basic.critical)
        self.assertFalse(basic.value.ca)
        usage = found[x509.KeyUsage.oid]
        self.assertTrue(usage.critical)
        self.assertTrue(usage.value.digital_signature)
        self.assertFalse(usage.value.key_cert_sign or usage.value.key_encipherment or usage.value.content_commitment)
        purposes = found[x509.ExtendedKeyUsage.oid]
        self.assertFalse(purposes.critical)
        self.assertEqual(list(purposes.value), [ExtendedKeyUsageOID.SERVER_AUTH])

    def test_the_private_key_reads_as_intended(self):
        key = serialization.load_der_private_key(tlspin.private_key(SEED), password=None)
        self.assertEqual(key.public_key().public_bytes_raw(), tlspin.public_key(SEED))

    def test_an_encrypted_key_is_refused_without_asking_the_terminal(self):
        key = ed25519.Ed25519PrivateKey.from_private_bytes(SEED).private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.BestAvailableEncryption(b"synthetic password"))
        with tempfile.TemporaryDirectory() as folder:
            cert, key_file = Path(folder) / "cert.pem", Path(folder) / "key.pem"
            cert.write_text(ssl.DER_cert_to_PEM_cert(tlspin.certificate(SEED)), encoding="ascii")
            key_file.write_bytes(key)
            with self.assertRaises(ValueError) as caught:
                tlspin.server_context(cert, key_file)
        self.assertEqual(str(caught.exception), "the hub's key file is encrypted, and the hub cannot type a password")


class Hub:
    """A one-connection TLS server on 127.0.0.1 that records the application bytes it received."""

    def __init__(self, context):
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.listener.settimeout(5)
        self.port = self.listener.getsockname()[1]
        self.received = b""
        self.thread = threading.Thread(target=self.serve, args=(context,), daemon=True)
        self.thread.start()

    def serve(self, context):
        try:
            connection, _ = self.listener.accept()
            connection.settimeout(5)
            with context.wrap_socket(connection, server_side=True) as tls:
                self.received = tls.recv(64)
                tls.sendall(b"ok")
        except OSError:  # ssl.SSLError included: a refused handshake ends here
            pass
        finally:
            self.listener.close()

    def connect(self, context):
        raw = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        try:
            return context.wrap_socket(raw)
        except BaseException:
            raw.close()
            raise

    def stop(self):
        self.thread.join(10)
        self.listener.close()


class FilesTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        self.cert, self.key = self.folder / "cert.pem", self.folder / "key.pem"

    def test_create_draws_its_seed_from_secrets_and_writes_both_files(self):
        with mock.patch.object(tlspin, "secrets") as drawn:
            drawn.token_bytes.return_value = SEED
            der = tlspin.create(self.cert, self.key)
        drawn.token_bytes.assert_called_once_with(32)
        self.assertEqual(der, tlspin.certificate(SEED))
        self.assertEqual(tlspin.load_certificate(self.cert), der)
        self.assertEqual(self.cert.read_text(encoding="ascii"), ssl.DER_cert_to_PEM_cert(der))
        key = base64.b64encode(tlspin.private_key(SEED)).decode("ascii")
        self.assertEqual(self.key.read_text(encoding="ascii"),
                         f"-----BEGIN PRIVATE KEY-----\n{key}\n-----END PRIVATE KEY-----\n")
        if os.name == "posix":
            self.assertEqual(self.key.stat().st_mode & 0o777, 0o600)

    def test_create_never_overwrites(self):
        for existing in (self.cert, self.key):
            with self.subTest(existing=existing.name):
                for path in (self.cert, self.key):
                    path.unlink(missing_ok=True)
                existing.write_text("keep")
                with self.assertRaises(FileExistsError):
                    tlspin.create(self.cert, self.key)
                self.assertEqual(existing.read_text(), "keep")
                other = self.key if existing == self.cert else self.cert
                self.assertFalse(other.exists())

    @unittest.skipUnless(os.name == "posix", "symbolic links need POSIX here")
    def test_create_never_follows_a_link(self):
        target = self.folder / "target"
        self.key.symlink_to(target)
        with self.assertRaises(FileExistsError):
            tlspin.create(self.cert, self.key)
        self.assertFalse(target.exists())
        self.assertFalse(self.cert.exists())

    def test_a_failed_write_leaves_neither_file(self):
        with mock.patch.object(tlspin.ssl, "DER_cert_to_PEM_cert", return_value=chr(0xe9)):
            with self.assertRaises(UnicodeEncodeError):
                tlspin.create(self.cert, self.key)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_load_certificate_reads_the_first_certificate(self):
        first, second = tlspin.certificate(SEED), tlspin.certificate(OTHER_SEED)
        key = f"-----BEGIN PRIVATE KEY-----\n{RFC8410_KEY}\n-----END PRIVATE KEY-----\n"
        for text in (ssl.DER_cert_to_PEM_cert(first), key + ssl.DER_cert_to_PEM_cert(first),
                     ssl.DER_cert_to_PEM_cert(first) + ssl.DER_cert_to_PEM_cert(second),
                     ssl.DER_cert_to_PEM_cert(first).replace("\n", "\r\n"),
                     "-----END CERTIFICATE-----\n" + ssl.DER_cert_to_PEM_cert(first)):
            with self.subTest(text=text[:40]):
                self.cert.write_bytes(text.encode("ascii"))
                self.assertEqual(tlspin.load_certificate(self.cert), first)

    def test_load_certificate_refuses_what_is_not_one(self):
        pem = ssl.DER_cert_to_PEM_cert(tlspin.certificate(SEED))
        body = pem.split("\n")[1]
        for text in ("", "certificate", f"-----BEGIN PRIVATE KEY-----\n{RFC8410_KEY}\n-----END PRIVATE KEY-----\n",
                     pem.replace("-----END CERTIFICATE-----", ""), pem.replace(body, body[:-1] + "!"),
                     "-----BEGIN CERTIFICATE-----\n-----END CERTIFICATE-----\n",
                     "-----BEGIN CERTIFICATE-----\naGVsbG8=\n-----END CERTIFICATE-----\n",
                     "-----BEGIN CERTIFICATE-----\nMAA=\n-----END CERTIFICATE-----\n",  # DER 30 00
                     pem.replace(body, body[:32] + "!" + body[32:]),
                     pem.replace("-----BEGIN CERTIFICATE-----\n", "-----BEGIN CERTIFICATE-----\n" + chr(0xe9)),
                     "comment " + chr(0xe9) + "\n" + pem):
            with self.subTest(text=ascii(text[:40])), self.assertRaises(ValueError) as caught:
                self.cert.write_bytes(text.encode("utf-8"))
                tlspin.load_certificate(self.cert)
            self.assertEqual(str(caught.exception), "a certificate file holds a PEM certificate")
            self.assertIsNone(caught.exception.__context__)


class ContextTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        folder = Path(temporary.name)
        self.cert, self.key = folder / "cert.pem", folder / "key.pem"
        self.der = tlspin.create(self.cert, self.key)
        self.other_cert, self.other_key = folder / "other-cert.pem", folder / "other-key.pem"
        self.other = tlspin.create(self.other_cert, self.other_key)

    def hub(self, cert=None, key=None):
        hub = Hub(tlspin.server_context(cert or self.cert, key or self.key))
        self.addCleanup(hub.stop)
        return hub

    def test_every_context_needs_tls_1_3(self):
        for context in (tlspin.server_context(self.cert, self.key), tlspin.pinned_context(self.der),
                        tlspin.pairing_context()):
            with self.subTest(context=context.protocol):
                self.assertEqual(context.minimum_version, ssl.TLSVersion.TLSv1_3)

    def test_no_context_logs_its_session_keys(self):
        with mock.patch.dict(os.environ, {"SSLKEYLOGFILE": str(self.cert.parent / "keys.log")}):
            contexts = (tlspin.server_context(self.cert, self.key), tlspin.pinned_context(self.der),
                        tlspin.pairing_context())
        for context in contexts:
            with self.subTest(context=context.protocol):
                self.assertIsNone(context.keylog_filename)

    def test_a_pinned_client_reaches_the_hub_over_tls_1_3(self):
        hub = self.hub()
        context = tlspin.pinned_context(self.der)
        context.verify_flags |= ssl.VERIFY_X509_STRICT
        with hub.connect(context) as tls:
            self.assertEqual(tls.version(), "TLSv1.3")
            self.assertEqual(tlspin.peer_certificate(tls), self.der)
            tlspin.check_pin(tls, self.der)
            tls.sendall(b"hello")
            self.assertEqual(tls.recv(2), b"ok")
        hub.stop()
        self.assertEqual(hub.received, b"hello")

    def test_a_pinned_client_trusts_only_its_pin(self):
        context = tlspin.pinned_context(self.der)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertFalse(context.check_hostname)
        self.assertTrue(context.verify_flags & ssl.VERIFY_X509_PARTIAL_CHAIN)
        # One certificate, and not a CA (get_ca_certs lists CAs only): no system trust was loaded.
        self.assertEqual(context.cert_store_stats(), {"x509": 1, "crl": 0, "x509_ca": 0})

    def test_another_certificate_is_refused_before_any_byte(self):
        hub = self.hub(self.other_cert, self.other_key)
        with self.assertRaises(ssl.SSLCertVerificationError):
            hub.connect(tlspin.pinned_context(self.der))
        hub.stop()
        self.assertEqual(hub.received, b"")

    def test_the_system_trust_refuses_the_hub(self):
        hub = self.hub()
        context = ssl.create_default_context()
        context.check_hostname = False
        with self.assertRaises(ssl.SSLCertVerificationError):
            hub.connect(context)

    def test_a_tls_1_2_client_is_refused(self):
        hub = self.hub()
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        context.maximum_version = ssl.TLSVersion.TLSv1_2
        with self.assertRaises(ssl.SSLError):
            hub.connect(context)

    def test_a_key_that_is_not_the_certificates_is_refused(self):
        with self.assertRaises(ssl.SSLError) as caught:
            tlspin.server_context(self.cert, self.other_key)
        self.assertEqual(caught.exception.reason, "KEY_VALUES_MISMATCH")

    def test_the_pairing_context_reads_whatever_certificate_the_hub_shows(self):
        hub = self.hub(self.other_cert, self.other_key)
        with hub.connect(tlspin.pairing_context()) as tls:
            self.assertEqual(tlspin.peer_certificate(tls), self.other)
            tlspin.check_pin(tls, self.other)
            with self.assertRaises(ssl.SSLCertVerificationError) as caught:
                tlspin.check_pin(tls, self.der)
            for der in (self.der, self.other):
                self.assertNotIn(der.hex()[:16], str(caught.exception))
        self.assertEqual(str(caught.exception), "the hub showed a certificate other than the pinned one")

    def test_a_peer_without_a_certificate_is_refused(self):
        for empty in (None, b""):
            tls = mock.Mock(spec=ssl.SSLSocket)
            tls.getpeercert.return_value = empty
            for call in (lambda: tlspin.peer_certificate(tls), lambda: tlspin.check_pin(tls, self.der)):
                with self.subTest(empty=empty), self.assertRaises(ssl.SSLCertVerificationError) as caught:
                    call()
                self.assertEqual(str(caught.exception), "the hub showed no certificate")
            tls.getpeercert.assert_called_with(binary_form=True)

    def test_a_pin_is_exactly_one_certificate(self):
        for pin in (b"", b"pin", b"\x30\x00", b"\x30\x03\x02\x01\x00", self.der + b"\x00", self.der + self.other,
                    self.der[:-1], self.der.hex(), None, bytearray(self.der)):
            with self.subTest(pin=ascii(pin)[:20]), self.assertRaises(ValueError) as caught:
                tlspin.pinned_context(pin)
            self.assertEqual(str(caught.exception), "a pin is the DER of one certificate")
            self.assertIsNone(caught.exception.__context__)


if __name__ == "__main__":
    unittest.main()
