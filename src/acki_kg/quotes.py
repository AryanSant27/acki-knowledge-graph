"""Quote validation: an extracted quote must appear in its source (masked) turn.

Matching tolerates differences the model's copying can introduce without changing
the words: Unicode normalization form, smart quotes/dashes, letter case, line
endings and runs of whitespace. It never tolerates different words, dropped
whitespace between words, or missing characters, so an absent quote never matches.
"""
from __future__ import annotations

import unicodedata

_PUNCT = str.maketrans({
    "‘": "'", "’": "'", "‚": "'", "‛": "'", "′": "'",
    "“": '"', "”": '"', "„": '"', "‟": '"', "″": '"', "«": '"', "»": '"',
    "‐": "-", "‑": "-", "‒": "-", "–": "-", "—": "-", "―": "-", "−": "-",
})


def normalize_for_match(s: str) -> str:
    """NFKC, unify smart quotes/dashes, drop invisible format chars, collapse whitespace, casefold."""
    s = unicodedata.normalize("NFKC", s)
    s = unicodedata.normalize("NFKC", s.casefold())
    s = s.translate(_PUNCT)
    # Zero-width and other format characters (category Cf) are invisible; ignore them.
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Cf")
    return " ".join(s.split())


def validate_quote(quote: str, turn_text: str, *, min_chars: int) -> bool:
    """True when the normalized quote is at least ``min_chars`` long and occurs in the turn."""
    q = normalize_for_match(quote)
    if not q or len(q) < min_chars:
        return False
    return q in normalize_for_match(turn_text)
