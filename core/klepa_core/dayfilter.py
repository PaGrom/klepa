"""Which of a person's sentences of a day may be offered for their note (#1031; docs/architecture.md: Each member's own
memory). Pure: what must not be kept anywhere (a password, a code, a text of somebody else's) never reaches the run that
picks, and what Core holds already or was told to forget is no note's matter."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from typing import NamedTuple

from .knowledge import normalize
from .locale import at_words, figure_words, lock_words, secret_words, unit_words, weekday_words
from .still_says import long_numbers

WORDS_MIN = 3  # fewer say nothing without the answer before them
SENTENCE_CHARS = 200
TYPED_CHARS = 500  # a longer typed text is most likely a pasted one
NEAR_SECONDS = 600.0  # around a message about a secret: the secret itself often comes alone
_LINK = re.compile(r"https?://|\bwww\.|\bt\.me/", re.IGNORECASE)
_QUOTED = re.compile(r"^\s*>\s", re.MULTILINE)
_WORD = re.compile(r"\w+")
_END = re.compile(r"[.!?\u2026]+[\"'\u00bb\u201c\u201d)]*\s+")
_SHORT = re.compile(r"(?<!\w)\w{1,3}\.\s+$")  # "Dr. ", "ca. "
_MIXED = re.compile(r"(?<![\w-])(?=[\w-]*\d)(?=[\w-]*[^\W\d_])[\w-]{5,}")  # letters with figures: "zima2019sneg"
# "3-year-old", "10-14-year", "2027th", "4K-screen"; "covid-19", "kv-12"; "vitamin-d3"
_PLAIN = re.compile(r"\d{1,4}(?:-\d{1,2})?(?:-?[^\W\d_]+)+|[^\W\d_]{1,8}-\d{1,2}|[^\W\d_]+-[^\W\d_]\d{1,2}")
_PAIRS = re.compile(r"(?<![\d.,:-])(\d\d)[ -](\d\d)(?![\d.,:-]*\d)")  # "44 17"
STEP = 5  # "30 40", "38-40"
SIZES = 2  # "size 36-37"
LAST_YEAR = 2035  # a later one is a code as likely as a year
_NUMBER = r"\d+(?:[ \u00a0\u202f.,]\d+)*"


@dataclass(frozen=True)
class Message:
    """A part of a message: `held`: Core made something of the message, `wish`: it asked to forget something."""

    row: int
    at: float
    text: str
    spoken: bool = False
    held: bool = False
    wish: bool = False
    outside: bool = False  # of the night before or after: only told so that a secret near it is known


class Sentence(NamedTuple):
    row: int
    nth: int  # among all sentences of its part, those left out too
    at: float
    text: str


def sentences(text: str) -> list[str]:
    """The text at its line ends, and after a stop before a space, but for one that shortens a word."""
    found = []
    for line in text.splitlines():
        start = 0
        for end in _END.finditer(line):
            before, after = line[start : end.end()], line[end.end() :]
            short = _SHORT.search(before) if end[0].strip() == "." else None
            if short is not None and (short[0][0].isupper() or not after[:1].isupper()):
                continue
            found.append(before)
            start = end.end()
        found.append(line[start:])
    return [one.strip() for one in found if one.strip()]


def is_pasted(text: str) -> bool:
    """Longer than anybody types, or with a link or a quotation: somebody else's words may be in it."""
    return len(text) > TYPED_CHARS or bool(_LINK.search(text) or _QUOTED.search(text))


def _pasted(message: Message) -> bool:
    return not message.spoken and is_pasted(message.text)  # nobody pastes a voice note, and a minute of talk is long


def says_secret(text: str) -> bool:
    """It has a word of a password or a code."""
    said = f" {' '.join(_WORD.findall(normalize(text)))} "
    return any(f" {word} " in said for word in secret_words())


def _secret(message: Message) -> bool:
    """It has a word for one, or is one: a single word of letters with figures, or a long one with signs in it."""
    if says_secret(message.text):
        return True
    alone = message.text.strip().strip(".,!?;:()\u2026")
    if len(alone.split()) != 1 or not any(ch.isalpha() for ch in alone):
        return False
    signs = any(not ch.isalnum() for ch in alone)
    return (len(alone) >= 5 and any(ch.isdigit() for ch in alone)) or (len(alone) >= 8 and signs)


def _short_code(sentence: str, pair: re.Match[str]) -> bool:
    """Two times two figures are a code, unless a word before them makes an hour of them ("at 14 30") or they are a
    range of something ("30 40 people")."""
    first, second = int(pair[1]), int(pair[2])
    before = _WORD.findall(normalize(sentence[: pair.start()]))[-1:]
    if first < 24 and second < 60 and before and before[0] in at_words() | weekday_words():
        return False
    after = _WORD.findall(normalize(sentence[pair.end() :]))[:1]
    near = second - first <= STEP or first % STEP == second % STEP == 0
    counted = bool(after) and (after[0] in unit_words() or (near and after[0].isalpha()))
    return not (first < second and (counted or second - first <= SIZES))


def _code(sentence: str) -> bool:
    """A number of four figures or more that is no day, no hour, no year of now, no sum and no measure, or a word that
    mixes letters and figures."""
    if any(not _PLAIN.fullmatch(one[0]) for one in _MIXED.finditer(sentence)):
        return True
    said = _WORD.findall(normalize(sentence))
    figure = any(
        (word.isdigit() or word in figure_words())
        and not (at and said[at - 1] in at_words() and (not word.isdigit() or int(word) <= 24))  # "it opens at 9"
        and not (said[at + 1 : at + 2] and said[at + 1] in unit_words())
        for at, word in enumerate(said)
    )
    if figure and any(f" {word} " in f" {' '.join(said)} " for word in lock_words()):  # "it opens with four and one"
        return True
    if any(_short_code(sentence, pair) for pair in _PAIRS.finditer(sentence)):
        return True
    words = "|".join(sorted(map(re.escape, unit_words()), key=len, reverse=True))
    signs = "|".join(re.escape(word) for word in unit_words() if len(word) > 2 or not word.isalnum())  # not "I'm 4417"
    sum_ = rf"{_NUMBER}\s*(?:{words})(?!\w)|(?<!\w)(?:{signs})\s*{_NUMBER}"
    bare = re.sub(sum_, "|", sentence, flags=re.IGNORECASE)
    long, years = long_numbers(bare)
    return bool(long) or any(int(year) > LAST_YEAR for year in years)


def offered(messages: Sequence[Message]) -> tuple[list[Sentence], dict[str, int]]:
    """The sentences the run may see, and how many messages or sentences were left out for which reason."""
    secret = [not _pasted(message) and _secret(message) for message in messages]
    times = [message.at for message, one in zip(messages, secret, strict=True) if one]
    kept, left = list[Sentence](), Counter[str]()
    for message, one in zip(messages, secret, strict=True):
        if message.outside:
            continue
        why = (
            "wish" if message.wish
            else "held" if message.held
            else "pasted" if _pasted(message)
            else "secret" if one
            else "near_secret" if any(abs(message.at - at) <= NEAR_SECONDS for at in times)
            else None
        )  # fmt: skip
        if why is not None:
            left[why] += 1
            continue
        for nth, text in enumerate(sentences(message.text)):
            if _code(text):
                left["code"] += 1
            elif len(_WORD.findall(text)) < WORDS_MIN:
                left["short"] += 1
            elif len(text) > SENTENCE_CHARS:
                left["long"] += 1
            else:
                kept.append(Sentence(message.row, nth, message.at, text))
    return kept, dict(left)
