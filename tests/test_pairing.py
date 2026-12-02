"""The 0.7.0 pairing code: 16 Crockford base32 characters, how a typed code is read, and errors that never repeat it.

- 80 bits from `secrets`, shown in four groups of four.
- A typed code is read as Crockford reads it: either case, hyphens ignored, O as 0, and I or L as 1. Spaces are
  ignored too.
- Everything else is refused, U and line endings included. The ASCII check comes before case folding, so a non-ASCII
  lookalike cannot fold into the alphabet.
- Every error is one of three fixed messages, so none can carry any part of the code.
"""
import random
import unittest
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


if __name__ == "__main__":
    unittest.main()
