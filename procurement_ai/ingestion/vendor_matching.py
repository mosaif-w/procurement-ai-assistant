"""Deciding whether two spellings are the same supplier.

The rules are general (legal endings, abbreviations, small typos). There is no
list of known suppliers here. When unsure, names are kept apart: wrongly merging
two suppliers is worse than leaving a duplicate for a person to merge.
"""

import re
from difflib import SequenceMatcher

LEGAL_ENDINGS = {"llc", "ltd", "limited", "inc", "plc", "fze", "fzco", "co"}
MATCH_THRESHOLD = 0.85


def normalise(name: str) -> list[str]:
    """'Blue-Dune Cleaning Products L.L.C' -> ['blue', 'dune', 'cleaning', 'products']."""
    words = re.sub(r"[^a-z0-9 ]", " ", name.lower().replace(".", "")).split()
    while len(words) > 1 and words[-1] in LEGAL_ENDINGS:
        words.pop()
    return words


def _squash(name: str) -> str:
    """Join the words, so 'Palm Line' equals 'Palmline' and OCR's lost spaces do not matter."""
    joined = "".join(normalise(name))
    for ending in LEGAL_ENDINGS:
        if len(ending) >= 3 and joined.endswith(ending):
            return joined.removesuffix(ending)
    return joined


def _is_abbreviation(short: str, full: str) -> bool:
    """'corp' or 'trdg' for 'corporation' or 'trading': same first letter, letters in order."""
    if len(short) < 3 or len(short) >= len(full) or short[0] != full[0]:
        return False
    letters = iter(full)
    return all(letter in letters for letter in short)


def _word_score(a: str, b: str) -> float:
    if a == b:
        return 1.0
    if _is_abbreviation(a, b) or _is_abbreviation(b, a):
        return 0.95
    similarity = SequenceMatcher(None, a, b).ratio()
    return similarity if similarity >= 0.85 else 0.0


def similarity(a: str, b: str) -> float:
    """0 to 1. Every word of the shorter name must match, in order, or the score is 0."""
    squashed = SequenceMatcher(None, _squash(a), _squash(b)).ratio()
    if squashed >= 0.95:
        return squashed
    first, second = sorted((normalise(a), normalise(b)), key=len)
    if len(first) < 2:
        return 0.0
    scores = [_word_score(x, y) for x, y in zip(first, second)]
    if min(scores) == 0:
        return 0.0
    missing_words = len(second) - len(first)
    return sum(scores) / len(scores) - 0.05 * missing_words


def best_match(name: str, candidates: dict[int, list[str]]) -> int | None:
    """Return the id whose known names fit best, or None if nothing fits or it is a tie."""
    ranked = sorted(
        ((max(similarity(name, known) for known in names), vendor_id)
         for vendor_id, names in candidates.items()), reverse=True)
    if not ranked or ranked[0][0] < MATCH_THRESHOLD:
        return None
    if len(ranked) > 1 and ranked[0][0] - ranked[1][0] < 0.03:
        return None
    return ranked[0][1]
