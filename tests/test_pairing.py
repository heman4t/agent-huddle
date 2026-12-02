"""The 0.7.0 pairing code and pairing proofs.

The proofs are covered from ProofVectorTests on; the code tests come first.

- 80 bits from `secrets`, shown in four groups of four.
- A typed code is read as Crockford reads it: either case, hyphens ignored, O as 0, and I or L as 1. Spaces are
  ignored too.
- Everything else is refused, U and line endings included. The ASCII check comes before case folding, so a non-ASCII
  lookalike cannot fold into the alphabet.
- Every error is one of three fixed messages, so none can carry any part of the code.
"""
import hmac
import json
import os
import random
import subprocess
import sys
import traceback
import unittest
from pathlib import Path
from unittest import mock

from agent_huddle import pairing

CODE = "D0XA7K2MQ9TB4WFH"  # synthetic
SHOWN = "D0XA-7K2M-Q9TB-4WFH"
# Characters that upper() folds into the alphabet or an alias, plus lookalike digits and Unicode spaces and dashes.
LOOKALIKES = (
    "\u0131",  # dotless i: upper() is "I"
    "\u0130",  # dotted capital I
    "\u017f",  # long s: upper() is "S"
    "\u212a",  # Kelvin sign
    "\u041e",  # Cyrillic capital O
    "\uff10",  # fullwidth digit zero
    "\uff4b",  # fullwidth small k
    "\u0663",  # Arabic-Indic digit three: str.isdigit() is true
    "\u2010",  # hyphen
    "\u2013",  # en dash
    "\u00a0",  # no-break space
    "\u3000",  # ideographic space
    "\u200b",  # zero-width space
    "\u0085",  # next line: str.strip() removes it
)
TWO_FROM_ONE = ("\u00df", "\ufb00")  # upper() gives "SS" and "FF": one character standing for two


def placed(character):
    """The character in place of a code character, and added to the code, at its start, middle and end."""
    return ([CODE[:i] + character + CODE[i + 1:] for i in (0, 8, 15)]
            + [CODE[:i] + character + CODE[i:] for i in (0, 8, 16)])


class SeededSecrets:
    """A stand-in for `secrets` with a fixed seed, offering the calls a code could be drawn with."""

    def __init__(self, seed):
        self._random = random.Random(seed)

    def choice(self, sequence):
        return self._random.choice(sequence)

    def randbelow(self, bound):
        return self._random.randrange(bound)

    def randbits(self, bits):
        return self._random.getrandbits(bits)

    def token_bytes(self, count):
        return self._random.randbytes(count)

    def SystemRandom(self):  # the name the secrets module uses
        return self._random


class AlphabetTests(unittest.TestCase):
    def test_the_alphabet_is_crockford_base32_and_a_code_holds_80_bits(self):
        self.assertEqual(pairing.ALPHABET, "0123456789ABCDEFGHJKMNPQRSTVWXYZ")  # no I, L, O or U
        self.assertEqual(len(set(pairing.ALPHABET)), 32)
        self.assertEqual(pairing.LENGTH * 5, 80)


class NewCodeTests(unittest.TestCase):
    def test_a_new_code_is_canonical(self):
        for _ in range(50):
            code = pairing.new_code()
            self.assertEqual(len(code), 16)
            self.assertLessEqual(set(code), set(pairing.ALPHABET))
            self.assertEqual(pairing.normalize(code), code)

    def test_new_codes_differ_and_every_position_uses_the_whole_alphabet(self):
        codes = [pairing.new_code() for _ in range(1000)]
        self.assertEqual(len(set(codes)), 1000)
        # A sorted, short or fixed position fails here. A correct code fails with probability about
        # 16 * 32 * (31/32)**1000, or 8e-12.
        for position in range(pairing.LENGTH):
            self.assertEqual({code[position] for code in codes}, set(pairing.ALPHABET), position)

    def test_the_code_comes_from_secrets_alone(self):
        def code(seed):
            with mock.patch.object(pairing, "secrets", SeededSecrets(seed)):
                return pairing.new_code()
        self.assertEqual(code(1), code(1))  # nothing but secrets supplies randomness
        self.assertNotEqual(code(1), code(2))  # and the code depends on it


class NormalizeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        def message(text):
            with cls().assertRaises(ValueError) as caught:
                pairing.normalize(text)
            return str(caught.exception)
        # One input for each kind of refusal: not ASCII, outside the alphabet, the wrong length.
        cls.messages = {message("\u0131"), message("#"), message("")}
        assert len(cls.messages) == 3, cls.messages

    def refused(self, text):
        """normalize and grouped both refuse text with the same fixed message, which therefore holds none of it."""
        with self.assertRaises(ValueError) as caught:
            pairing.normalize(text)
        self.assertIn(str(caught.exception), self.messages)
        with self.assertRaises(ValueError) as shown:
            pairing.grouped(text)
        self.assertEqual(str(shown.exception), str(caught.exception))

    def test_typed_forms_read_as_the_canonical_code(self):
        for typed in (CODE, SHOWN, SHOWN.lower(), " d0xa 7k2m-q9tb  4wfh ", "D0XA--7K2M--Q9TB--4WFH", "-" + CODE + "-"):
            with self.subTest(typed=typed):
                self.assertEqual(pairing.normalize(typed), CODE)

    def test_o_reads_as_zero_and_i_and_l_as_one(self):
        self.assertEqual(pairing.normalize("DOXA-7K2M-Q9TB-4WFH"), CODE)
        self.assertEqual(pairing.normalize("doxa-7k2m-q9tb-4wfh"), CODE)
        self.assertEqual(pairing.normalize("IiLl-ABCD-2222-EFGH"), "1111ABCD2222EFGH")

    def test_every_other_ascii_character_is_refused_anywhere(self):
        # Substituted, a character wrongly accepted would leave 16. Inserted, one wrongly ignored would leave the code.
        taken = set(pairing.ALPHABET) | set("OIL")
        for character in map(chr, range(128)):
            if character.upper() in taken or character in " -":
                continue
            for text in placed(character):
                with self.subTest(text=text):
                    self.refused(text)

    def test_u_is_refused_in_either_case(self):
        self.refused(CODE[:15] + "U")
        self.refused(CODE[:15] + "u")

    def test_a_line_ending_is_refused_so_a_reader_removes_it_first(self):
        for ending in ("\n", "\r\n", "\r"):
            with self.subTest(ending=ending):
                self.refused(SHOWN + ending)

    def test_a_non_ascii_lookalike_is_refused_even_where_it_would_fold_into_the_alphabet(self):
        for character in LOOKALIKES:
            for text in placed(character):
                with self.subTest(text=ascii(text)):
                    self.refused(text)
        for character in TWO_FROM_ONE:
            with self.subTest(character=ascii(character)):
                self.refused(CODE[:8] + character + CODE[10:])  # 15 characters, which upper() makes 16

    def test_a_code_has_exactly_sixteen_characters(self):
        for text in ("", " ", "-", "----", CODE[:15], SHOWN[:-1], CODE + "0", SHOWN + "-0"):
            with self.subTest(text=text):
                self.refused(text)


class GroupedTests(unittest.TestCase):
    def test_a_code_is_shown_in_four_groups_of_four(self):
        self.assertEqual(pairing.grouped(CODE), SHOWN)
        self.assertEqual(pairing.grouped("doxa7k2mq9tb4wfh"), SHOWN)

    def test_a_shown_code_reads_back_as_itself(self):
        for _ in range(50):
            code = pairing.new_code()
            self.assertEqual(pairing.normalize(pairing.grouped(code)), code)


# The published version 1 vectors. The inputs are synthetic and public, and independent implementations reproduced
# every value before it was frozen. Any change to a value here is a new protocol version, never an edit.
DER = b"agent-huddle test certificate v1"
RELAY_DER = b"agent-huddle test relay certificate v1"
CREDENTIAL = "ah1_test-machine_test-secret"
CREDENTIAL_SHA256 = "a95c86e59ff4b8f5353f9b01ed4bf23dddc41568cfae5cd94b27abf72b1f74ea"
NONCE = bytes(range(32))
K1 = "40605942ccbf7191d67a26f83efab281ed5a98861bd80cc191e16e0477a515ab"
FP1 = "7f96d7630b822381c462dd346349b42556a6846ec39126b11be8bbf4e00d26c8"
VECTORS = (  # name, typed code, certificate, nonce, K, fp, client_proof, server_proof
    ("base", SHOWN, DER, NONCE, K1, FP1,
     "57b6cc89f5363ab7bf24b1ac0dc7cb8a5e03fbba25e1d90579e51838e417a019",
     "be2c41841f9b323e687e5c04db8c5887d9e49c6889e84b45a91ce46483c91df3"),
    ("the same code typed differently", "doxa 7k2m q9tb 4wfh", DER, NONCE, K1, FP1,
     "57b6cc89f5363ab7bf24b1ac0dc7cb8a5e03fbba25e1d90579e51838e417a019",
     "be2c41841f9b323e687e5c04db8c5887d9e49c6889e84b45a91ce46483c91df3"),
    ("a relay's certificate", SHOWN, RELAY_DER, NONCE, K1,
     "26b0429620047313dd800f486776bf593bc88b4cc008ea1c9896e193dbfa4f32",
     "a977a18288352ef5da7e3a9062c3b3523b5236bd99d8421093e4fffd57e7e14d",
     "2829b0026c943bb8269af32017a3c93a47ab9c7a112e6f3f859bc99b2bd5c89c"),
    ("another nonce", SHOWN, DER, bytes(range(32, 64)), K1, FP1,
     "0f2fe550e04ffe58589ceb5934f7a4da23dee98bd4726fc19407b4b9eb85a4bd",
     "2ee6598b944adc44e69e7c00d3102bf7d36f7fbdaf359426496fdbe7cc6027f2"),
    ("another code", "1111-ABCD-2222-EFGH", DER, NONCE,
     "0b4ea2e785b185b779162310d8f5ef6e4d83a9e2d8bd812b57c2c7ba0132ceea", FP1,
     "c788bb91f36e631bbb504ecf8a0db1b287379db02ea90ad2df1074eb150b1977",
     "d2b5cd38ff302a00208900c91cc11005d8d0f9076d1a90a60c4b25de3e0c4605"),
)
CLIENT_MESSAGE_1 = ("ah-pair-v1|client|7f96d7630b822381c462dd346349b42556a6846ec39126b11be8bbf4e00d26c8|"
                    "000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f")


class ProofVectorTests(unittest.TestCase):
    def test_the_published_vectors(self):
        for name, code, der, nonce, key, fp, client, server in VECTORS:
            with self.subTest(vector=name):
                self.assertEqual(pairing.invite_key(code).hex(), key)
                self.assertEqual(pairing.fingerprint(der).hex(), fp)
                key, fp = bytes.fromhex(key), bytes.fromhex(fp)
                self.assertEqual(pairing.client_proof(key, fp, nonce).hex(), client)
                self.assertEqual(pairing.server_proof(key, fp, nonce, CREDENTIAL).hex(), server)
                self.assertNotEqual(client, server)

    def test_the_messages_are_fixed_length_ascii(self):
        fp = bytes.fromhex(FP1)
        client = pairing.client_message(fp, NONCE)
        server = pairing.server_message(fp, NONCE, CREDENTIAL)
        self.assertEqual(client, CLIENT_MESSAGE_1.encode("ascii"))
        self.assertEqual(server, CLIENT_MESSAGE_1.replace("|client|", "|server|").encode("ascii")
                         + b"|" + CREDENTIAL_SHA256.encode("ascii"))
        self.assertEqual((len(client), len(server)), (147, 212))

    def test_the_server_proof_covers_the_credential(self):
        # Every vector uses one credential, so they alone would not notice a fixed string hashed in its place.
        key, fp = bytes.fromhex(K1), bytes.fromhex(FP1)
        other = CREDENTIAL[:-1] + "u"
        for call, arguments in ((pairing.server_message, (fp, NONCE)), (pairing.server_proof, (key, fp, NONCE))):
            with self.subTest(call=call.__name__):
                self.assertNotEqual(call(*arguments, other), call(*arguments, CREDENTIAL))

    def test_the_short_key_is_the_first_64_bits_of_the_pin(self):
        self.assertEqual(pairing.short_key(bytes.fromhex(FP1)), "7f96-d763-0b82-2381")

    def test_a_relay_is_detected(self):
        # The hub checks with its own certificate's pin; a relay showed the client another certificate.
        key = bytes.fromhex(K1)
        expected = pairing.client_proof(key, pairing.fingerprint(DER), NONCE)
        relayed = pairing.client_proof(key, pairing.fingerprint(RELAY_DER), NONCE)
        self.assertFalse(pairing.proof_matches(expected, relayed))
        self.assertTrue(pairing.proof_matches(expected, pairing.client_proof(key, pairing.fingerprint(DER), NONCE)))

    def test_a_fake_hub_is_detected(self):
        # A server that does not know K cannot produce the server proof the client expects.
        fp = bytes.fromhex(FP1)
        expected = pairing.server_proof(bytes.fromhex(K1), fp, NONCE, CREDENTIAL)
        forged = pairing.server_proof(pairing.invite_key("1111-ABCD-2222-EFGH"), fp, NONCE, CREDENTIAL)
        self.assertFalse(pairing.proof_matches(expected, forged))

    def test_proofs_are_compared_in_constant_time(self):
        expected, received = bytes.fromhex(K1), bytes.fromhex(FP1)
        with mock.patch.object(pairing.hmac, "compare_digest", wraps=hmac.compare_digest) as compare:
            self.assertFalse(pairing.proof_matches(expected, received))
        compare.assert_called_once()
        self.assertCountEqual(compare.call_args.args, (expected, received))

    def test_a_nonce_is_32_bytes_from_secrets_alone(self):
        self.assertEqual(len(pairing.new_nonce()), 32)
        self.assertEqual(len({pairing.new_nonce() for _ in range(100)}), 100)
        # All 32 bytes are one draw, returned as drawn: a 32-byte nonce carrying 4 random bytes fails here.
        with mock.patch.object(pairing, "secrets") as drawn:
            self.assertIs(pairing.new_nonce(), drawn.token_bytes.return_value)
        drawn.token_bytes.assert_called_once_with(32)


class ProofInputTests(unittest.TestCase):
    """Every refusal is one of a few fixed messages, so none can repeat a key, pin, nonce, proof or credential."""

    @classmethod
    def setUpClass(cls):
        def message(call, *arguments):
            with cls().assertRaises(ValueError) as caught:
                call(*arguments)
            return str(caught.exception)
        cls.messages = {
            message(pairing.from_hex, "0"),
            message(pairing.proof_matches, b"", b""),
            message(pairing.server_proof, bytes(32), bytes(32), bytes(32), ""),
            message(pairing.fingerprint, b""),
        }
        assert len(cls.messages) == 4, cls.messages

    def refused(self, call, *arguments):
        with self.assertRaises(ValueError) as caught:
            call(*arguments)
        self.assertIn(str(caught.exception), self.messages)

    def test_hex_is_exactly_64_lowercase_characters(self):
        for _, _, _, _, key, fp, client, server in VECTORS:
            for text in (key, fp, client, server):
                self.assertEqual(pairing.from_hex(text).hex(), text)
        refused = (FP1[:63], FP1 + "0", FP1.upper(), FP1[:-1] + "A", FP1[:-1] + "g", FP1[:-1] + " ", " " + FP1[1:],
                   FP1 + "\n", FP1[:-1] + "\n", FP1 + "\r\n", FP1[:-1] + "\uff10", FP1[:-1] + "\u0663", "",
                   "  " + FP1[2:], FP1[:32] + "\t\t" + FP1[34:], None, 7, FP1.encode("ascii"), bytes.fromhex(FP1))
        for text in refused:
            with self.subTest(text=ascii(text)):
                self.refused(pairing.from_hex, text)

    def test_every_32_byte_parameter_takes_exactly_32_bytes(self):
        key, fp = bytes.fromhex(K1), bytes.fromhex(FP1)
        calls = {
            "client_message": (pairing.client_message, (fp, NONCE)),
            "server_message": (pairing.server_message, (fp, NONCE, CREDENTIAL)),
            "client_proof": (pairing.client_proof, (key, fp, NONCE)),
            "server_proof": (pairing.server_proof, (key, fp, NONCE, CREDENTIAL)),
            "proof_matches": (pairing.proof_matches, (key, fp)),
            "short_key": (pairing.short_key, (fp,)),
        }
        wrong = (bytes(31), bytes(33), b"", K1, FP1[:32], bytearray(32), None)
        for name, (call, arguments) in calls.items():
            for position, argument in enumerate(arguments):
                if argument is CREDENTIAL:
                    continue
                for value in wrong:
                    changed = arguments[:position] + (value,) + arguments[position + 1:]
                    with self.subTest(call=name, position=position, value=ascii(value)):
                        self.refused(call, *changed)

    def test_a_credential_is_non_empty_ascii_text(self):
        key, fp = bytes.fromhex(K1), bytes.fromhex(FP1)
        for credential in ("", "ah1_m\u00e9chine_secret", CREDENTIAL.encode("ascii"), None):
            with self.subTest(credential=ascii(credential)):
                self.refused(pairing.server_message, fp, NONCE, credential)
                self.refused(pairing.server_proof, key, fp, NONCE, credential)

    def test_a_certificate_is_non_empty_bytes(self):
        for der in (b"", DER.decode("ascii"), bytearray(DER), None):
            with self.subTest(der=ascii(der)):
                self.refused(pairing.fingerprint, der)

    def test_the_invite_key_refuses_what_normalize_refuses(self):
        for code in ("", CODE[:15], CODE[:15] + "U", CODE[:8] + "\u0131" + CODE[9:]):
            with self.subTest(code=ascii(code)):
                with self.assertRaises(ValueError) as expected:
                    pairing.normalize(code)
                with self.assertRaises(ValueError) as caught:
                    pairing.invite_key(code)
                self.assertEqual(str(caught.exception), str(expected.exception))


# Join lines, version 1: "ah1:" + host:port[,host:port...] + ":" + code [+ ":sha256=" + 64 lowercase hex].
# Non-ASCII test characters are built with chr() so this file stays ASCII.
TAILNET_LINE = ("ah1:100.101.102.103:8770,hub.example.ts.net:8770,[fd7a:115c:a1e0::1]:8770:" + SHOWN
                + ":sha256=" + FP1)
LINES = (  # line, addresses, pin
    ("ah1:192.168.1.20:8770:" + SHOWN, (("192.168.1.20", 8770),), None),
    ("ah1:127.0.0.1:8770:" + SHOWN, (("127.0.0.1", 8770),), None),
    (TAILNET_LINE, (("100.101.102.103", 8770), ("hub.example.ts.net", 8770), ("fd7a:115c:a1e0::1", 8770)),
     bytes.fromhex(FP1)),
    ("ah1:[::1]:1,localhost:65535:" + SHOWN + ":sha256=" + FP1, (("::1", 1), ("localhost", 65535)), bytes.fromhex(FP1)),
)
LONGEST_NAME = ".".join(("a" * 63, "b" * 63, "c" * 63, "d" * 61))  # 253 characters, the most DNS allows
HOSTS = ("1.2.3.4", "255.255.255.255", "127.0.0.1", "169.254.1.1",
         "::1", "fd00::1", "2001:db8::1:0:0:1", "1::", "64:ff9b::102:304",
         "2001:db8:1:2:3:4:5:6", "2001:db8:0:1:1:1:1:1",  # canonical with no "::": no zero run, or one zero alone
         "hub", "localhost", "hub.local", "a-b.c-d.example", "xn--bcher-kva.example", "a1.b2", "x" * 63, LONGEST_NAME,
         "0xhub")
REFUSED_ADDRESSES = (
    # the shape of host:port
    "", "hub", "hub:", ":8770", "[fd00::1]", "[fd00::1]8770", "[fd00::1:8770", "fd00::1:8770", "hub:8770:1",
    # ports
    "hub:0", "hub:65536", "hub:99999", "hub:123456", "hub:08770", "hub:+8770", "hub:-1", "hub:8770 ", "hub: 8770",
    "hub:8_770", "hub:1_0", "hub:" + chr(0x663), "hub:8770" + chr(0x663),
    # IPv6: brackets, one spelling, no zone, not IPv4-mapped, not unspecified
    "[]:8770", "[FD00::1]:8770", "[fd00:0:0::1]:8770", "[fd00::1%eth0]:8770", "[fe80::1%25en0]:8770",
    "[::ffff:1.2.3.4]:8770", "[::ffff:102:304]:8770", "[1.2.3.4]:8770", "[hub]:8770", "[[fd00::1]]:8770",
    "[fd00::1]]:8770", "[::]:8770", "[fe80::1]:8770", "[febf::1]:8770",
    # IPv4, and names that a resolver reads as IPv4 (WHATWG: the last label is a number, decimal or 0x hex)
    "0.0.0.0:8770", "010.1.1.1:8770", "1.2.3:8770", "256.1.1.1:8770", "1.2.3.4.5:8770", "hub.123:8770", "123:8770",
    "1.2.3." + chr(0xff14) + ":8770", "127.1:8770", "2130706433:8770", "0x0:8770", "0x:8770", "0x7f000001:8770",
    "0x7f.0x0.0x0.0x1:8770", "0177.0x1:8770", "hub.0x1:8770", "hub.0xcafe:8770",
    # host names
    "Hub.local:8770", "hub.local.:8770", "hub..local:8770", ".hub:8770", "-hub:8770", "hub-:8770", "h_b:8770",
    "x" * 64 + ":8770", LONGEST_NAME + "e:8770", "user@hub:8770", "https://hub:8770", "hub/x:8770", "hub?x:8770",
    "hub#x:8770", "hub x:8770", " hub:8770", "hub\t:8770", "h" + chr(0x131) + ":8770", chr(0xff48) + "ub:8770",
)


class JoinLineTests(unittest.TestCase):
    """Every refusal is one of a few fixed messages: a misplaced field can put the code where an address belongs."""

    @classmethod
    def setUpClass(cls):
        def message(call, *arguments):
            try:
                call(*arguments)
            except ValueError as error:
                return str(error)
            raise AssertionError(f"{call.__name__} accepted {arguments!r}")
        cls.messages = {
            message(pairing.parse_join_line, "ah1:" + chr(0x131)),
            message(pairing.parse_join_line, "ah2:"),
            message(pairing.parse_join_line, "ah1:" + ",".join(f"h{i}:1" for i in range(9)) + ":" + SHOWN),
            message(pairing.parse_join_line, "ah1:h:1,h:1:" + SHOWN),
            message(pairing.parse_address, "h"),
            message(pairing.parse_address, "h:0"),
            message(pairing.parse_address, "H:1"),
            message(pairing.parse_address, "[FD00::1]:1"),
            message(pairing.parse_address, "0.0.0.0:1"),
            message(pairing.from_hex, ""),
            message(pairing.normalize, ""),
            message(pairing.normalize, "#"),
            message(pairing.normalize, chr(0x131)),
            message(pairing.short_key, b""),
            message(pairing.join_line, (("h", 1),), None),
        }
        assert len(cls.messages) == 15, cls.messages

    def refused(self, call, *arguments):
        with self.assertRaises(ValueError) as caught:
            call(*arguments)
        self.assertIn(str(caught.exception), self.messages)
        # ipaddress quotes its input in its own errors, so none may travel with a refusal, even hidden by "from None"
        self.assertIsNone(caught.exception.__context__)
        self.assertIsNone(caught.exception.__cause__)

    def test_lines_round_trip(self):
        for line, addresses, pin in LINES:
            with self.subTest(line=line):
                parsed = pairing.parse_join_line(line)
                self.assertEqual(parsed, pairing.JoinLine(addresses, CODE, pin))
                self.assertEqual(pairing.join_line(addresses, CODE, pin), line)
                self.assertEqual(pairing.join_line(parsed.addresses, parsed.code, parsed.pin), line)

    def test_the_code_is_read_as_crockford_reads_it(self):
        expected = pairing.parse_join_line("ah1:192.168.1.20:8770:" + SHOWN)
        for code in ("d0xa-7k2m-q9tb-4wfh", "DOXA-7K2M-Q9TB-4WFH", CODE):
            with self.subTest(code=code):
                self.assertEqual(pairing.parse_join_line("ah1:192.168.1.20:8770:" + code), expected)

    def test_address_order_is_kept(self):
        addresses = (("hub.local", 8770), ("192.168.1.20", 8770), ("fd00::1", 8770))
        for order in (addresses, addresses[::-1]):
            line = "ah1:" + ",".join(pairing.format_address(*address) for address in order) + ":" + SHOWN
            with self.subTest(first=order[0][0]):
                self.assertEqual(pairing.parse_join_line(line).addresses, order)
                self.assertEqual(pairing.join_line(order, CODE), line)

    def test_one_to_eight_distinct_addresses(self):
        eight = tuple((f"hub{i}", 8770) for i in range(8))
        two_ports = (("hub", 8770), ("hub", 8771))
        for addresses in (eight, two_ports):
            self.assertEqual(pairing.parse_join_line(pairing.join_line(addresses, CODE)).addresses, addresses)
        for addresses in ((), eight + (("hub8", 8770),), (("hub", 8770), ("hub", 8770)),
                          (("fd00::1", 1), ("hub", 2), ("fd00::1", 1))):
            line = "ah1:" + ",".join(pairing.format_address(*address) for address in addresses) + ":" + SHOWN
            with self.subTest(addresses=addresses):
                self.refused(pairing.parse_join_line, line)
                self.refused(pairing.join_line, addresses, CODE)

    def test_every_canonical_host_round_trips(self):
        for host in HOSTS:
            for port in (1, 80, 8770, 65535):
                with self.subTest(host=host, port=port):
                    text = pairing.format_address(host, port)
                    self.assertEqual(text, f"[{host}]:{port}" if ":" in host else f"{host}:{port}")
                    self.assertEqual(pairing.parse_address(text), (host, port))
                    line = pairing.join_line(((host, port),), CODE)
                    self.assertEqual(pairing.parse_join_line(line), pairing.JoinLine(((host, port),), CODE, None))

    def test_refused_addresses(self):
        for text in REFUSED_ADDRESSES:
            with self.subTest(text=ascii(text)):
                self.refused(pairing.parse_address, text)
                self.refused(pairing.parse_join_line, "ah1:" + text + ":" + SHOWN)
                self.refused(pairing.parse_join_line, "ah1:192.168.1.20:8770," + text + ":" + SHOWN)

    def test_only_text_is_parsed(self):
        # The pair reply's addresses come from network JSON, so a value of another type is refused, not crashed on.
        for value in (None, 8770, b"hub:8770", bytearray(b"hub:8770"), ["hub:8770"]):
            with self.subTest(value=ascii(value)):
                self.refused(pairing.parse_address, value)
                self.refused(pairing.parse_join_line, value)
        self.refused(pairing.parse_join_line, ("ah1:hub:8770:" + SHOWN).encode("ascii"))

    def test_join_line_takes_host_and_port_pairs(self):
        for addresses in (("hub", 8770), "hub:8770", [["hub", 8770]], (["hub", 8770],), ({"hub": 0, 8770: 0},),
                          (("hub", 8770, 1),), (("hub",),), None):
            with self.subTest(addresses=ascii(addresses)):
                self.refused(pairing.join_line, addresses, CODE)
        for code in (None, CODE.encode("ascii"), 7, "", CODE[:15], CODE + "U"):
            with self.subTest(code=ascii(code)):
                self.refused(pairing.join_line, (("hub", 8770),), code)

    def test_format_refuses_what_parse_refuses(self):
        for host, port in (("Hub", 8770), ("[::1]", 8770), ("fd00::1%eth0", 8770), ("::ffff:102:304", 8770),
                           ("FD00::1", 8770), ("::", 8770), ("0.0.0.0", 8770), ("hub.", 8770), ("", 8770),
                           ("hub", 0), ("hub", 65536), ("hub", "8770"), ("hub", True), ("hub", 8770.0),
                           (None, 8770), (b"hub", 8770)):
            with self.subTest(host=ascii(host), port=ascii(port)):
                self.refused(pairing.format_address, host, port)
                self.refused(pairing.join_line, ((host, port),), CODE)

    def test_the_pin_is_the_last_field(self):
        line = "ah1:192.168.1.20:8770:" + SHOWN
        self.assertEqual(pairing.parse_join_line(line + ":sha256=" + FP1).pin, bytes.fromhex(FP1))
        for text in (line + ":sha256=" + FP1.upper(), line + ":sha256=" + FP1[:63], line + ":sha256=" + FP1 + "0",
                     line + ":sha256=", line + ":SHA256=" + FP1, line + ":sha256:" + FP1, line + ":" + FP1,
                     line + ":sha256=" + FP1 + ":sha256=" + FP1, "ah1:192.168.1.20:8770:sha256=" + FP1,
                     "ah1:192.168.1.20:8770:sha256=" + FP1 + ":" + SHOWN):
            with self.subTest(text=text):
                self.refused(pairing.parse_join_line, text)
        for pin in (bytes(31), bytes(33), FP1, bytearray(32), b"", False, 0, ""):  # only None means no pin
            with self.subTest(pin=ascii(pin)):
                self.refused(pairing.join_line, (("hub", 8770),), CODE, pin)

    def test_whole_line_refusals(self):
        line = "ah1:192.168.1.20:8770:" + SHOWN
        for text in ("", "ah1", "ah1:", "AH1:" + line[4:], "ah2:" + line[4:], "ah1;" + line[4:], " " + line,
                     line + " ", line + "\n", line + "\r\n", line + "\t", line + chr(0), line + chr(0x7f),
                     line.replace("-", " "), line.replace("-", chr(0x2010)), line + chr(0xa0), line[:-1] + chr(0x131),
                     "ah1:192.168.1.20:8770", "ah1:192.168.1.20:8770:", line + ":", line + ",", line[:-1] + "U",
                     line[:-1], line + "X", "ah1:" + SHOWN, "ah1:[::1]:" + SHOWN, line + ":sha256=BAD"):
            with self.subTest(text=ascii(text)):
                self.refused(pairing.parse_join_line, text)

    def test_no_refusal_repeats_any_part_of_the_line(self):
        # Each of these puts a code where an address or a port belongs. The last two codes, which normalize reads,
        # reach ipaddress as a host, so the whole traceback is checked, not only the message.
        digits, hex_digits = "1234567890123456", "abcdef0123456789"
        for line in ("ah1:" + SHOWN + ":192.168.1.20:8770", "ah1:" + SHOWN + ":8770:" + SHOWN,
                     "ah1:192.168.1.20:" + SHOWN + ":8770", "ah1:[" + SHOWN + "]:8770:" + SHOWN,
                     "ah1:" + digits + ":8770:" + SHOWN, "ah1:[" + hex_digits + "]:8770:" + SHOWN):
            with self.subTest(line=line), self.assertRaises(ValueError) as caught:
                pairing.parse_join_line(line)
            self.assertIn(str(caught.exception), self.messages)
            shown = "".join(traceback.format_exception(caught.exception))
            for part in (SHOWN, CODE, "D0XA", "4WFH", "192.168", "8770", digits, "1234", "3456", hex_digits, "abcd",
                         "6789"):
                self.assertNotIn(part, shown)

    def test_the_parsed_line_never_shows_the_code(self):
        parsed = pairing.parse_join_line(TAILNET_LINE)
        for text in (repr(parsed), str(parsed)):
            for part in (CODE, SHOWN, *SHOWN.split("-")):
                with self.subTest(part=part):
                    self.assertNotIn(part, text)
                    self.assertNotIn(part.lower(), text)

    def test_parsing_and_formatting_never_touch_the_network(self):
        # A child in which socket cannot be imported, so no resolver is reachable however it is named or bound.
        child = """if True:
            import json, sys
            sys.modules["socket"] = sys.modules["_socket"] = None
            from agent_huddle import pairing
            cases = json.load(sys.stdin)
            for line in cases["lines"]:
                parsed = pairing.parse_join_line(line)
                if pairing.join_line(parsed.addresses, parsed.code, parsed.pin) != line:
                    sys.exit("a line did not round-trip")
            for text in cases["refused"]:
                try:
                    pairing.parse_address(text)
                except ValueError:
                    continue
                sys.exit("an address was accepted")
        """
        source = str(Path(pairing.__file__).resolve().parents[1])
        cases = json.dumps({"lines": [line for line, _, _ in LINES], "refused": REFUSED_ADDRESSES})
        env = {name: os.environ[name] for name in ("PATH", "SYSTEMROOT") if name in os.environ}
        env.update(PYTHONPATH=source, PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1")
        run = subprocess.run([sys.executable, "-c", child], cwd=source, input=cases, env=env, capture_output=True,
                             text=True, timeout=60)
        self.assertEqual((run.returncode, run.stderr), (0, ""))


if __name__ == "__main__":
    unittest.main()
