"""Pairing a machine with a hub (0.7.0): the invite code.

A code has 16 Crockford base32 characters (80 bits), drawn from `secrets`, and is shown in four groups of four.

Reading a typed code is forgiving in the Crockford way:
- lower case is accepted;
- spaces and ASCII hyphens are ignored;
- O reads as 0, and I or L as 1.

Everything else is refused, U included, and the ASCII check comes before any case folding, so no non-ASCII
lookalike can fold into the alphabet. A code is a secret, so no error repeats the text it was given.
"""
from __future__ import annotations

import secrets

ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"  # Crockford base32: no I, L, O or U
LENGTH = 16  # 80 bits
_READ_AS = {"O": "0", "I": "1", "L": "1"}
_IGNORED = " -"


def new_code() -> str:
    """A fresh code in canonical form: LENGTH characters of ALPHABET and no separators."""
    return "".join(secrets.choice(ALPHABET) for _ in range(LENGTH))


def normalize(text: str) -> str:
    """The canonical form of a typed code. Anything else raises ValueError, which names no part of the text."""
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
