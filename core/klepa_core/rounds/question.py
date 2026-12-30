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

from ..called import bent, called, sounds
from ..host import websearch
from ..locale import common_words, money_words, month_words, street_words
from ..payments import names_money
from ..search import plain
from .own import bare, said_as

REASONS = {
    "name": "It names a person, or has a word that is somebody's name here. Ask without it, or in other words.",
    "date": "It holds a whole day, or a number that reads as one (2.5, 7/8), which may not leave. Ask with the month, "
    "the weekday, or without the number.",
    "sum": "It holds a sum of money, which may not leave. Ask without it.",
    "street": "It holds a street with a number, which may not leave. Ask without the number, or with the part of town.",
}
_WORD = re.compile(r"[^\W\d_]+")
_FIGURES = re.compile(r"\d+")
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
        rf"{_DAY}(?:[\s-]?[^\W\d_]{{1,3}}\b|\.)?\s*(?:of\s+)?{month}",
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


def heard(text: str) -> set[str]:
    """Its words by their sound, one spelling for either script ("Djordje", "Dorde")."""
    return {word.replace("di", "d") for word in sounds(text)}


@functools.lru_cache(maxsize=1024)
def _heard_as(word: str) -> frozenset[str]:
    """How a word of a name may sound in the other script: itself, and its cases of four letters or more, for among
    shorter ones too many words are alike."""
    cases = {sound for form in bent(word) | bent(plain(word)) for sound in heard(form) if len(sound) > 3}
    return frozenset(cases | heard(word))


def _names(text: str, people: Collection[str]) -> bool:
    """Any word of a name, in any of its forms, but for everyday ones. "Aunt Olga" keeps an aunt in too: she can ask in
    another word. Written in the other script it is the same name, and so is its short form: she asks in the language of
    the place, and the family has its names in its own."""
    known = {
        bare(word) for name in people for word in _WORD.findall(name.casefold())
        if len(word) > 2 and word not in common_words()
    }  # fmt: skip
    said = {bare(word) for word in _WORD.findall(text.casefold())}
    if any(said_as(word, one) for word in said for one in known) or any(called(text, name) for name in people):
        return True
    others = heard(" ".join(word for word in _WORD.findall(text.casefold()) if word not in common_words()))
    return any(others & _heard_as(one) or any(_long(name) and said_as(word, name) for name in heard(one)
                                              for word in others) for one in known)  # fmt: skip


def named_in(text: str, name: str, *, written: bool = False) -> bool:
    """Whether a town's name stands in the text, in any case and in either script. An everyday word is a name only where
    it is written as one ("Nice", "Novi Sad"). `written`: so must every word of it be."""
    words = [word for word in _WORD.findall(name) if len(word) > 1]
    names = [word for word in _WORD.findall(text) if word[0].isupper()]
    if not written and len(words) > 1 and name.casefold() in text.casefold():
        return True

    def there(word: str) -> bool:
        if word in names:
            return True
        if len(word) < 3 or word.casefold() not in common_words():
            return len(word) > 2 and _names(" ".join(names) if written else text, [word])
        forms = {bare(word.casefold()), *heard(word)}
        others = {form for name in names for form in (bare(name.casefold()), *heard(name))}
        return any(said_as(form, other) for form in forms for other in others)

    return bool(words) and all(there(word) for word in words)


def _long(sound: str) -> bool:
    """A name of which the beginning is enough across scripts, whatever its ending: "iran" is no Ira."""
    return len(sound) > 5


@functools.lru_cache(maxsize=1024)
def _houses(address: str) -> tuple[tuple[str, frozenset[str]], ...]:
    """Each number of an address with the two words next to it, which are the street's when it is the house's: the town
    beside the number of a bus is no address. They stand before the number, or else after it, or before the comma. A
    post code is no house."""
    found, last = [], list[str]()
    for part in address.split(","):
        before, ends = list[str](), 0
        for number in _FIGURES.finditer(part):
            before += _telling(part[ends : number.start()])
            ends = number.end()
            words = before[-2:] or _telling(part[ends:])[:2] or last[-2:]
            if len(number.group()) < 5 and words:
                found.append((number.group(), frozenset(heard(" ".join(words)))))
        last = _telling(part[ends:])
    return tuple(found)


def _telling(text: str) -> list[str]:
    small = common_words() | street_words()
    return [word for word in _WORD.findall(text.casefold()) if len(word) > 2 and word not in small]


def _at_home(text: str, addresses: Collection[str]) -> bool:
    """The street and the house of an address the family has: many write a street without the word "street", and Core
    does not know a street from a hotel."""
    numbers, said = set(_FIGURES.findall(text)), heard(text)
    return any(
        number in numbers and any(said_as(word, one) for word in said for one in street if len(word) > 2)
        for address in addresses
        for number, street in _houses(address)
    )


def refused(
    text: object, people: Collection[str], addresses: Collection[str] = (), *, field: bool = False
) -> str | None:
    """Why these words may not leave, as a key of `REASONS` here or of the web search's; None when they may. `people`
    and `addresses`: all that Klepa knows, as far as the person of the round may; `field`: one of a tool's own, which
    may be a day."""
    if (why := websearch.problem(text)) is not None:
        return why
    said = _ALWAYS_OPEN.sub(" ", websearch.unhidden(str(text)))
    if field and _ISO_DAY.fullmatch(said.strip()):
        return None
    if _names(said, people):
        return "name"
    if _whole_day().search(said):
        return "date"
    if _street().search(said) or _at_home(said, addresses):
        return "street"
    return "sum" if names_money(said) or _money().search(said) else None


def reason(why: str) -> str:
    return REASONS.get(why) or websearch.REASONS[why]
