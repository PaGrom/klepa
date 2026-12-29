"""What a question of a round may say on its way out (#638). It goes to a stranger's server, and nobody reads it before,
so more is kept in than in a person's own turn: whoever is named, a sum, a street with its number, a whole day, which
would tell when the home is empty. Core refuses such a question and says why; it cuts nothing out of it, for what is
left may ask something else.

Code cannot see that a question is about somebody's health or money troubles: the instruction forbids these.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Collection, Iterable

from ..host import websearch
from ..locale import common_words, money_words, month_words, street_words
from ..payments import names_money
from .own import bare, said_as

REASONS = {
    "name": "It names a person. Ask without the name.",
    "date": "It holds a whole day, which may not leave. Ask with the month, or the weekday, instead.",
    "sum": "It holds a sum of money, which may not leave. Ask without it.",
    "street": "It holds a street with a number, which may not leave. Ask with the town or the part of it.",
}
_WORD = re.compile(r"[^\W\d_]+")
_ISO_DAY = re.compile(r"\d{4}-\d\d-\d\d")
_DAY = r"(?:0?[1-9]|[12]\d|3[01])"
_MONTH = r"(?:0?[1-9]|1[0-2])"
_BEFORE = r"(?<![\w:])(?<!\d[.,/-])"
_ALWAYS_OPEN = re.compile(r"\b24\s?/\s?7\b")


def _any_of(words: Iterable[str]) -> str:
    return "|".join(re.escape(word) for word in sorted(words, key=len, reverse=True))


@functools.cache
def _whole_day() -> re.Pattern[str]:
    """A day with its month, with or without the year, in words of any language Core knows or in figures."""
    month = rf"(?:{_any_of(month_words())})\b"
    ways = [
        rf"\d{{4}}[-./]{_MONTH}[-./]{_DAY}(?!\d)",
        rf"{_DAY}[-./]\s?{_MONTH}[-./]\s?(?:\d{{4}}|\d\d)(?!\d)",
        rf"{_DAY}[./]{_MONTH}(?![\d%])",
        rf"{_MONTH}/{_DAY}(?![\d%])",
        rf"{_DAY}(?:\s?[^\W\d_]{{1,3}}\b|\.)?\s*(?:of\s+)?{month}",
        rf"{month}\.?\s*(?:the\s+)?{_DAY}(?:[^\W\d_]{{1,3}})?\b(?!:\d)",
    ]
    return re.compile(rf"{_BEFORE}(?:{'|'.join(ways)})", re.IGNORECASE)


@functools.cache
def _money() -> re.Pattern[str]:
    words = _any_of(money_words())
    return re.compile(rf"\d\s?(?:k\s|[^\W\d_]{{2,8}}\s)?(?:{words})\b|\b(?:{words})\.?\s?\d", re.IGNORECASE)


@functools.cache
def _street() -> re.Pattern[str]:
    """Up to three words may stand between the street and the number: its name. A year is no number of a house."""
    ends = _any_of(word[1:] for word in street_words() if word.startswith("-"))
    whole = _any_of(word for word in street_words() if not word.startswith("-"))
    street = rf"(?<!\w)(?:(?:{whole})|[^\W\d_-]+(?:[\s-](?=str|gas|pla|weg|all))?(?:{ends}))(?!\w)\.?"
    number = r"(?<![\w.,:/-])(?!(?:19|20)\d\d\b)\d{1,4}\s?[^\W\d_]?(?![\w:])"
    name = r"(?:[\s,]+[^\W\d_][\w'\u2019.-]*){0,3}"
    return re.compile(rf"{street}{name}[\s,]*{number}|{number}{name}[\s,]+{street}", re.IGNORECASE)


def _names(text: str, people: Collection[str]) -> bool:
    """Any word of a name, in any of its forms, but for everyday ones. "Aunt Olga" keeps an aunt in too: she can ask in
    another word."""
    known = {
        bare(word) for name in people for word in _WORD.findall(name.casefold())
        if len(word) > 2 and word not in common_words()
    }  # fmt: skip
    said = {bare(word) for word in _WORD.findall(text.casefold())}
    return any(said_as(word, one) for word in said for one in known)


def refused(text: object, people: Collection[str], *, field: bool = False) -> str | None:
    """Why these words may not leave, as a key of `REASONS` here or of the web search's; None when they may. `people`:
    everybody Klepa knows, as far as the person of the round may; `field`: one of a tool's own, which may be a day."""
    if (why := websearch.problem(text)) is not None:
        return why
    said = _ALWAYS_OPEN.sub(" ", websearch.unhidden(str(text)))
    if field and _ISO_DAY.fullmatch(said.strip()):
        return None
    if _names(said, people):
        return "name"
    if _whole_day().search(said):
        return "date"
    if _street().search(said):
        return "street"
    return "sum" if names_money(said) or _money().search(said) else None


def reason(why: str) -> str:
    return REASONS.get(why) or websearch.REASONS[why]
