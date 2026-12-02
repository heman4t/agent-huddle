"""The 0.7.0 pairing code: 16 Crockford base32 characters, how a typed code is read, and errors that never repeat it.

decision.md §7 N1 and design-server.md §4 set the rules.
- 80 bits from `secrets`, shown in four groups of four.
- O reads as 0, and I and L read as 1.
- Spaces and ASCII hyphens are ignored.
- Everything else is refused before case folding, so a non-ASCII lookalike cannot fold into the alphabet.
"""
import unittest
from unittest import mock

from agent_huddle import pairing

CODE = "D0XA7K2MQ9TB4WFH"  # synthetic
SHOWN = "D0XA-7K2M-Q9TB-4WFH"
# Lookalikes that fold into the alphabet, or into an alias, under str.upper(), plus Unicode spaces and dashes.
LOOKALIKES = (
    "ı",  # dotless i: upper() is "I"
    "İ",  # dotted capital I
    "ſ",  # long s: upper() is "S"
    "K",  # Kelvin sign
    "О",  # Cyrillic capital O
    "０",  # fullwidth digit zero
    "ｋ",  # fullwidth small k
    "٣",  # Arabic-Indic digit three: str.isdigit() is true
    "‐",  # hyphen
    "–",  # en dash
    " ",  # no-break space
    "​",  # zero-width space
)


def windows(code):
    """Every four-character run of a code, in both cases: what an error message must never contain."""
    return [part for i in range(len(code) - 3) for part in (code[i:i + 4], code[i:i + 4].lower())]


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

    def test_new_codes_differ_and_use_the_whole_alphabet(self):
        codes = [pairing.new_code() for _ in range(1000)]
        self.assertEqual(len(set(codes)), 1000)
        # 16,000 draws: a symbol is missing with probability about 32 * (31/32)**16000, which is 0 to working precision.
        self.assertEqual(set("".join(codes)), set(pairing.ALPHABET))

    def test_every_character_comes_from_secrets(self):
        with mock.patch.object(pairing.secrets, "choice", return_value="7") as choice:
            self.assertEqual(pairing.new_code(), "7" * 16)
        self.assertEqual(choice.call_args_list, [mock.call(pairing.ALPHABET)] * 16)


class NormalizeTests(unittest.TestCase):
    def test_typed_forms_read_as_the_canonical_code(self):
        for typed in (CODE, SHOWN, SHOWN.lower(), " d0xa 7k2m-q9tb  4wfh ", "D0XA--7K2M--Q9TB--4WFH", "-" + CODE + "-"):
            with self.subTest(typed=typed):
                self.assertEqual(pairing.normalize(typed), CODE)

    def test_o_reads_as_zero_and_i_and_l_as_one(self):
        self.assertEqual(pairing.normalize("DOXA-7K2M-Q9TB-4WFH"), CODE)
        self.assertEqual(pairing.normalize("doxa-7k2m-q9tb-4wfh"), CODE)
        self.assertEqual(pairing.normalize("IiLl-ABCD-2222-EFGH"), "1111ABCD2222EFGH")

    def refused(self, text):
        with self.assertRaises(ValueError) as caught:
            pairing.normalize(text)
        message = str(caught.exception)
        if any(character.isalnum() for character in text):  # "", " " and "-" are in any sentence
            self.assertNotIn(text, message)
        for part in windows(CODE):
            self.assertNotIn(part, message)
        return message

    def test_every_other_ascii_character_is_refused(self):
        # Inserted, not substituted: a character that was wrongly ignored would leave a valid code behind.
        taken = set(pairing.ALPHABET) | set("OIL")
        for character in map(chr, range(128)):
            if character.upper() in taken or character in " -":
                continue
            with self.subTest(character=repr(character)):
                self.refused(CODE[:8] + character + CODE[8:])

    def test_u_is_refused_in_either_case(self):
        self.refused(CODE[:15] + "U")
        self.refused(CODE[:15] + "u")

    def test_a_non_ascii_lookalike_is_refused_even_where_it_would_fold_into_the_alphabet(self):
        for character in LOOKALIKES:
            with self.subTest(character=ascii(character)):
                self.refused(CODE[:8] + character + CODE[9:])  # substituted: the length stays 16
                self.refused(CODE[:8] + character + CODE[8:])  # inserted: a separator would be dropped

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

    def test_an_invalid_code_is_not_shown(self):
        for text in (CODE[:15], CODE[:15] + "U", CODE[:8] + "ı" + CODE[9:]):
            with self.subTest(text=ascii(text)), self.assertRaises(ValueError):
                pairing.grouped(text)


if __name__ == "__main__":
    unittest.main()
