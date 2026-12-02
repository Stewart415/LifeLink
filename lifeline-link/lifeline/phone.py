"""Phone-number normalisation.

The APIs disagree on format:
- Loss of Connectivity:      "61412345678"   (no plus)
- Location Retrieval/Verify: "+61412345678"  (E.164, plus required; a string, not a number)
Normalise in one place and convert at the edge of each adapter.
"""
from __future__ import annotations

import re


def normalise(number: str) -> str:
    """Return the canonical form '61XXXXXXXXX' (11 digits)."""
    digits = re.sub(r"[^\d]", "", str(number))
    if digits.startswith("0") and len(digits) == 10:
        digits = "61" + digits[1:]
    if not (digits.startswith("61") and len(digits) == 11):
        raise ValueError(f"Not an Australian mobile number in a recognised format: {number!r}")
    return digits


def to_e164(number: str) -> str:
    return "+" + normalise(number)


def to_loc(number: str) -> str:
    return normalise(number)
