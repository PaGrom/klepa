"""What a number of few digits is the number of: "room 7" is no "bus 7", and in another language it is "room 7" too
(#1039, #1153). A letter's room is often remembered in the letter's words, and a plan is in the person's."""

from __future__ import annotations

import functools
import re

from .knowledge import normalize
from .locale import NUMBERED, day_glue, own_words

_WORD = re.compile(r"\w+")
_AFTER = re.compile(r"(?:-\w{1,2})?\.?\s+([^\W\d_]+)")  # "7 floor", "7. floor", and "7th" of other languages
AFTER_IT = {"room", "floor"}  # "7th floor"; but "3rd place" is no seat, and "12 doors" are twelve


@functools.cache
def _words() -> dict[str, frozenset[str]]:
    listed = [(normalize(word), kind) for kind in NUMBERED for word in own_words(kind)]
    return {word: frozenset(kind for its, kind in listed if its == word) for word, _ in listed}


def kinds_of(word: str) -> frozenset[str]:
    """What a number beside this word is the number of; a listed form only."""
    return _words().get(normalize(word), frozenset())


def is_number_word(word: str) -> bool:
    return normalize(word) in {normalize(one) for one in own_words("number")}


def word_before(text: str, start: int) -> str:
    """The word that names the number which begins there, a small one skipped; "room" of "the room number is 7" too."""
    counted = ""
    for low in reversed(_WORD.findall(normalize(text[:start]))):
        if is_number_word(low):
            counted = counted or low
        elif kinds_of(low) or (len(low) > 2 and low not in day_glue()):
            return str(low)
    return counted


def word_after(text: str, end: int) -> str:
    found = _AFTER.match(text, end)
    return "" if found is None else str(normalize(found[1]))


def kinds(text: str, number: str) -> set[str]:
    """What the number is the number of, wherever it stands in the text."""
    found: set[str] = set()
    for one in re.finditer(r"(?<![\w.,:])\d+(?:[^\W\d_]\b)?(?![.,:]?\d)", text):
        if normalize(one[0]).lstrip("0") == number.lstrip("0"):
            found |= kinds_of(word_before(text, one.start())) | (kinds_of(word_after(text, one.end())) & AFTER_IT)
    return found
