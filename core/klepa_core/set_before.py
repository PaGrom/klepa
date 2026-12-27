"""#1153: a plan or a reminder that was set before something was forgotten, or kept from one of those it reminds, stays
due and is said without it.

The words that were set stay as they are; what a reader is told of them is made when it is told (`Unsaid.left`). So
what is put back is said again by itself, two people of one reminder may read two texts, and a wrong cut loses nothing.
A wrong cut may still make somebody miss something, so a part goes only when the text is about the fact and says what it
says: its number with the word that names it, its day, its hour, or most of its words. One word two texts share tells
nothing ("I am afraid of the dentist" takes nothing from "dentist, 9 am"), unless it is a present's."""

from __future__ import annotations

import functools
import json
import re
import sqlite3
from collections.abc import Callable, Collection, Mapping, Sequence
from typing import Any, NamedTuple

from .knowledge import TELLING_DIGITS, Said, normalize
from .locale import birth_words, common_words, day_glue, little_words, month_words, own_words, weekday_words
from .matters import item_visible
from .no_longer import _NUMBER, FORGOTTEN, PRIVATE, One, _numbers, gone
from .not_told import _names_its_day
from .numbered import AFTER_IT, is_number_word, kinds, kinds_of, word_after, word_before
from .still_says import (
    _A_DATE,
    _A_RUN,
    SHOWN,
    _one_number,
    _one_word,
    _same_word,
    _telling,
    _within,
    long_numbers,
    of_a_present,
)

NO_WORDS = (
    "its words are gone: somebody had them forgotten or keeps them. Say that something is set for this time and who "
    "set it, that you can no longer say what it is, and nothing of why; guess nothing"
)
_WORD = re.compile(r"\w+")
# where one part of a text ends and the next begins; not inside a number ("89,90"), and see `_goes_on`
_BETWEEN = re.compile(r"\s*(?:[,;:]\s+|[.!?\u2026]+\s+|\s[-\u2010-\u2015]\s|[()\n])\s*")
_CUT_SHORT = re.compile(r"\b\w{1,4}\s*$")  # "no. 7", "br. 7"
_HOUR = re.compile(r"(?:[01]?\d|2[0-3])[:.][0-5]\d")
_SIGNS = {"\u20ac": "euro"}
SURELY = 6  # a number of so many digits is no other one by chance, round or not


class _Unsaid(NamedTuple):
    fact: Said
    kept: bool  # by another: it takes nothing from what the reader asked for in their own words
    thing: frozenset[str]  # the words of what it is about, but for a person of the family: they never go by themselves
    words: tuple[frozenset[str], ...]  # the telling words of its statement and of its quote
    units: frozenset[str]  # those of them that only name a number
    present: bool  # a present's: one word is enough
    since: float
    key: str | None
    marks: frozenset[str]  # how its words begin: a text with none of them does not tell it
    papers: bool = True  # whether it goes out of what a paper said too: not when only its keeper ever said it


class Unsaid:
    """What one reader is not to be told any more, for the texts of plans and reminders."""

    def __init__(self, conn: sqlite3.Connection, person: str, now: float) -> None:
        self.conn, self.person = conn, person
        self.names = tuple(str(row[0]) for row in conn.execute("SELECT name FROM member"))
        self.all = [found for one in gone(conn, person, now) if (found := self._of(one)) is not None]

    def _of(self, one: One) -> _Unsaid | None:
        row = self.conn.execute("SELECT name, aliases FROM entity WHERE id = ?", (one.thing,)).fetchone()
        about = () if row is None else (str(row["name"]), *json.loads(row["aliases"] or "[]"))
        kept = one.how != FORGOTTEN
        found = of_said(one.fact, about, self.names, kept=kept, since=one.since, key=one.key, papers=one.how != PRIVATE)
        return None if self._known(one, found) else found

    def _known(self, one: One, unsaid: _Unsaid) -> bool:
        """The reader has it all the same, theirs or the family's: told anew, or never the only fact that says so."""
        rows = self.conn.execute(
            "SELECT statement FROM fact WHERE space_id IN ('shared', ?) AND superseded_by IS NULL "
            "AND status != 'hidden' AND key IS NOT ? AND (entity_id = ? OR statement = ? OR quote = ?)",
            (f"personal:{self.person}", one.key, one.thing, one.fact.statement, one.fact.quote),
        ).fetchall()
        its = (one.fact.statement, one.fact.quote)
        return any(row["statement"] in its or without(str(row["statement"]), unsaid, self.names) != row["statement"]
                   for row in rows)  # fmt: skip

    def left(self, text: str, at: float, *, own: bool = False, paper: bool = False, fact: str | None = None) -> str:
        """The text, set at that time, without it; "" when nothing is left that says anything. `own`: the reader's own
        words, which only a forgetting takes something from. `paper`: a document said it to all who may read it, and
        what another says for themselves alone was never in there. `fact`: the one the plan was made from."""
        words, left = _begin(text), text
        for one in self.all:
            if one.since < at or (own and one.kept) or (paper and not one.papers) or not one.marks & words:
                continue
            left = without(left, one, self.names, about_it=fact is not None and one.key == fact)
        return left

    def item(self, item: sqlite3.Row | Mapping[str, Any]) -> str:
        """What this reader is told of a plan's text."""
        source = item["source"]
        return self.left(
            str(item["text"]), _set_at(item), own=self._theirs(item, source), paper=source == "document",
            fact=item["fact_key"],
        )  # fmt: skip

    def reminder(self, row: sqlite3.Row) -> str:
        """The same of a reminder's. One set later with the plan's words has them from the plan."""
        item = self.conn.execute("SELECT * FROM item WHERE id = ?", (row["item_id"],)).fetchone()
        at, source, fact = _set_at(row), None, None
        if item is not None:
            source, fact = item["source"], item["fact_key"]
            at = min(at, _set_at(item)) if item["text"] == row["text"] else at
        return self.left(str(row["text"]), at, own=self._theirs(row, source), paper=source == "document", fact=fact)

    def _theirs(self, row: sqlite3.Row | Mapping[str, Any], source: str | None) -> bool:
        return row["created_by"] == self.person and source in (None, "person")


def _set_at(row: sqlite3.Row | Mapping[str, Any]) -> float:
    return float(row["created_at"] if row["text_at"] is None else row["text_at"])


@functools.lru_cache(maxsize=4096)
def of_said(
    fact: Said, about: tuple[str, ...], names: tuple[str, ...], *, kept: bool = False, since: float = 0.0,
    key: str | None = None, papers: bool = True,
) -> _Unsaid:  # fmt: skip
    """All that is asked of a fact again and again, worked out once."""
    words = tuple(_tellings(text, names) for text in (fact.statement, fact.quote))
    thing = frozenset().union(*(_tellings(name, names) for name in about))
    units = {word_after(text, one.end) for text in (fact.statement, fact.quote) for one in _found(text)}
    units |= {word for some in words for word in some if kinds_of(word) or is_number_word(word)}
    present = kept and of_a_present(fact.statement, next(iter(about), None), fact.quote, "", names)
    everyday = common_words() | little_words() | day_glue()
    marks = [word for word in _WORD.findall(normalize(f"{fact.statement} {fact.quote}")) if word not in everyday]
    marks += [fact.value or "", *about]
    return _Unsaid(
        fact, kept, thing, words, frozenset(units - thing), present, since, key, _begin(" ".join(marks)), papers
    )


def _begin(text: str) -> frozenset[str]:
    """How its words begin, and that it has a number: two forms of a word begin with the same two letters."""
    words = _WORD.findall(normalize(text))
    return frozenset("0" if any(ch.isdigit() for ch in word) else word[:2] for word in words)


@functools.lru_cache(maxsize=4096)
def _tellings(text: str, names: tuple[str, ...]) -> frozenset[str]:
    births = tuple(birth_words())  # everybody has a birthday
    return frozenset(low for _, low in _telling(text, names) if not low.startswith(births))


def _in(word: str, others: Collection[str]) -> bool:
    return any(_one_word(word, one) for one in others)


# ---- a text and a fact ---------------------------------------------------------------------------------------------
def without(text: str, one: _Unsaid, names: tuple[str, ...], *, about_it: bool = False) -> str:
    """The text without what tells the fact; "" when nothing is left that says anything. `about_it`: surely about the
    thing of the fact, whatever its words."""
    about_it = about_it or _is_about(text, one, names)
    parts, tells, named = _parts(text), _tells_words(text, one, names), bool(_thing_in(text, one))
    kept: list[tuple[str, str]] = []
    cut = False  # the part before was
    changed = False
    for before, part in parts:
        if cut and part and _hangs_on(part):  # "(or 4712)", after "code 4711"
            continue
        left = _less(part, one, names, about_it=about_it, tells=tells, named=named) if part else part
        cut = left != part
        changed |= cut
        if left or not part:
            kept.append((before, left))
    if not changed:
        return text
    kept = [(before, part) for before, part in kept if part]
    done = "".join((before if at else "") + part for at, (before, part) in enumerate(kept))
    done += ")" * (done.count("(") - done.count(")"))
    return done if _says_something(done) else ""


def _is_about(text: str, one: _Unsaid, names: tuple[str, ...]) -> bool:
    """Whether a text is about what the fact is about: it names the thing, or shares words with the fact that do more
    than name a number. A thing with a name in another language than the fact's words is no help there."""
    said = _tellings(text, names)
    if any(_in(word, said) for word in one.thing):
        return True
    its = frozenset().union(*one.words) - one.units
    shared = sum(_in(word, said) for word in its)
    return shared > 1 or (shared == 1 and not any(_in(word, its) for word in one.thing))


def _tells_words(text: str, one: _Unsaid, names: tuple[str, ...]) -> bool:
    """Whether a text says most of what a fact without a number or a day says; of a present, a word of it."""
    fact, said = one.fact, _tellings(text, names)
    if one.present:
        return any(_in(word, said) for some in one.words for word in some)
    if (fact.value is not None or _found(fact.quote)) and not one.kept:
        return False
    its = [some - one.units for some in one.words]
    return any((many := sum(_in(word, said) for word in some)) > 1 and many > len(some) / 2 for some in its)


def _less(part: str, one: _Unsaid, names: tuple[str, ...], *, about_it: bool, tells: bool, named: bool) -> str:
    """A part of a text without what tells the fact. What is said of two numbers at once, or denied, would be wrong
    with one of them gone: only the thing's name stays of it, when the text has it (`named`)."""
    if tells and _is_its_words(part, one, names):
        return "" if one.present else _thing_in(part, one)
    if not _says_value(part, one, about_it):
        return part
    words, its = list(_WORD.finditer(part)), set(_WORD.findall(normalize(f"{one.fact.quote} {one.fact.value or ''}")))
    its = {word for word in its if any(ch.isdigit() for ch in word)} or its
    found = None
    for many in range(1, len(words) + 1):
        for first in range(len(words) - many + 1):
            if not any(_same_figure(word[0], its) for word in words[first : first + many]):
                continue
            start, end = _with_its_names(words, first, first + many, one)
            head, tail = part[: words[start].start()], part[words[end - 1].end() :]
            left = _tidy(head, tail)
            if left != part and not _says_value(left, one, about_it):
                found = found or (left, tail)
        if found is not None:
            break
    if found is None:
        return _thing_in(part, one)
    left, tail = found
    others = [number for number in _found(tail) if not number.hour]
    denied = own_words("not") & set(_WORD.findall(normalize(part)))
    if (others or denied) and (named or _thing_in(part, one)):
        return _thing_in(part, one)
    return left if _says_something(left) else ""


def _same_figure(word: str, its: Collection[str]) -> bool:
    low = normalize(word)
    return low in its or (low.isdigit() and any(one.lstrip("0") == low.lstrip("0") or low in one for one in its))


def _is_its_words(part: str, one: _Unsaid, names: tuple[str, ...]) -> bool:
    said = _tellings(part, names)
    its = frozenset().union(*one.words)
    shared = frozenset(word for word in said if _in(word, its))
    if one.present:
        gift = any(_in(word, one.thing) for word in shared)
        return gift or (bool(shared) and shared == said and min(map(len, one.words)) < 3)
    shared, said = (frozenset(word for word in some if not _in(word, one.thing)) for some in (shared, said))
    return len(shared) > 1 or (bool(shared) and shared == said)


def _thing_in(part: str, one: _Unsaid) -> str:
    """The name of the thing as it stands there."""
    found = [word for word in _WORD.finditer(part) if _in(normalize(word[0]), one.thing)]
    return part[found[0].start() : found[-1].end()] if len(found) == 1 else " ".join(word[0] for word in found)


# ---- its number, its day ------------------------------------------------------------------------------------------
class _Number(NamedTuple):
    whole: str  # its digits, however it is written: "89,90" and "89.90"; and the letter of a "7a"
    hour: bool
    start: int
    end: int


@functools.lru_cache(maxsize=4096)
def _found(text: str) -> tuple[_Number, ...]:
    dates = [day.span() for day in _A_DATE.finditer(text) if not _HOUR.fullmatch(day[0])]
    return tuple(
        _Number(whole[0] + _letter(text, one.end()), _HOUR.fullmatch(one[0]) is not None, *one.span())
        for one in _NUMBER.finditer(text)
        if (whole := _numbers(one[0])) and not any(start <= one.start() < end for start, end in dates)
    )


def _letter(text: str, at: int) -> str:
    found = re.match(r"[^\W\d_]\b", text[at:])
    return "" if found is None else str(normalize(found[0]))


def _labels(text: str, number: _Number) -> set[str]:
    """The words that name a number there, before it and right after it."""
    sign = {_SIGNS.get(ch, "") for ch in text[max(0, number.start - 2) : number.start] + text[number.end :][:2]}
    return ({word_before(text, number.start), word_after(text, number.end)} | sign) - {""} - little_words()


def _says_value(part: str, one: _Unsaid, about_it: bool) -> bool:
    """Whether the part says the fact's number, day or value."""
    fact = one.fact
    dated = (fact.kind or "").startswith("date")
    if dated and about_it and (_names_its_day(part, fact) or _within(fact.quote, part)):
        return True
    value = fact.quote if dated or fact.value is None else fact.value
    its = _found(value)
    if not its:
        return about_it and not dated and fact.value is not None and _within(value, part)
    if not dated and any(
        _one_number(mine, other) and (about_it or len(mine) >= SURELY or not mine.endswith("00"))
        for mine in long_numbers(part)[0]
        for other in long_numbers(value)[0]
    ):
        return True
    return any(
        _same_number(part, number, one, about_it, one_value=len(its) == 1)
        for number in _found(part)
        if any(number.whole == other.whole and number.hour == other.hour for other in its if not dated or other.hour)
    )


def _same_number(part: str, number: _Number, one: _Unsaid, about_it: bool, *, one_value: bool) -> bool:
    """The number stands for the same: it is long and not round, or a room's as in the fact, or the text is about the
    thing and names the number alike. An hour of the same thing needs no name."""
    fact = one.fact
    if number.hour:
        return about_it
    if len(number.whole) >= TELLING_DIGITS and not number.whole.endswith("00"):
        return True
    field = _WORD.findall(normalize((fact.kind or "").partition(":")[2])) if one_value else []
    texts = (fact.statement, fact.quote)
    its_kinds = {kind for text in texts for kind in kinds(text, number.whole)}.union(*map(kinds_of, field))
    there = kinds_of(word_before(part, number.start)) | (kinds_of(word_after(part, number.end)) & AFTER_IT)
    if there & its_kinds:
        return True
    names = {name for text in texts for its in _found(text) if its.whole == number.whole for name in _labels(text, its)}
    return about_it and any(_same_word(mine, name) for mine in _labels(part, number) for name in names.union(field))


def _with_its_names(words: Sequence[re.Match[str]], start: int, end: int, one: _Unsaid) -> tuple[int, int]:
    """The stretch with the words beside it that belong to it: "in the room 7", "89,90 euro", "Monday, 18 January"."""
    fact, text = one.fact, words[0].string
    dated = (fact.kind or "").startswith("date") and not any(number.hour for number in _found(text))
    days = month_words().keys() | weekday_words() if dated else set()
    names = {name for said in (fact.statement, fact.quote) for its in _found(said) for name in _labels(said, its)}
    names |= set(_WORD.findall(normalize((fact.kind or "").partition(":")[2])))
    kinds_there = frozenset().union(*map(kinds_of, names))
    if not dated:  # the street with the house
        names |= set(_WORD.findall(normalize(fact.value or "")))
    names = {name for name in names if len(name) > 2 and not _in(name, one.thing)}

    def belongs(at: int) -> bool:
        low = normalize(words[at][0])
        if _in(low, one.thing):
            return False
        if low in days or (dated and low.isdigit()) or is_number_word(low) or kinds_of(low) & kinds_there:
            return True
        return len(low) > 2 and any(_same_word(low, name) for name in names)

    def one_number(at: int) -> bool:
        """The word and the next are one number: "89,90", "18.01", "0176 123 45 67", "7th"."""
        first, last = words[at].end(), words[at + 1].start()
        between = text[first:last]
        if any(run.start() < first and last < run.end() for run in _A_RUN.finditer(text)) and (
            any(len(number) >= TELLING_DIGITS for number in long_numbers(fact.value or fact.quote)[0])
        ):
            return True
        digits = words[at][0].isdigit(), words[at + 1][0].isdigit()
        return len(between) == 1 and (
            (all(digits) and between in ".,:/-") or (digits[0] and between == "-" and len(words[at + 1][0]) < 3)
        )

    small = _small()
    while end < len(words) and (belongs(end) or one_number(end - 1)):
        end += 1
    while start and (  # "br. 7"
        belongs(start - 1)
        or one_number(start - 1)
        or normalize(words[start - 1][0]) in small
        or (words[start][0][0].isdigit() and words[start - 1][0].isalpha() and len(words[start - 1][0]) < 3)
    ):
        start -= 1
    return start, end


# ---- the text itself ---------------------------------------------------------------------------------------------
def _parts(text: str) -> list[tuple[str, str]]:
    """The parts of a text, each with what stands before it."""
    found, start, before = [], 0, ""
    for mark in _BETWEEN.finditer(text):
        if mark[0].startswith(".") and _goes_on(text[start : mark.start()], text[mark.end() :]):
            continue
        found.append((before, text[start : mark.start()]))
        start, before = mark.end(), mark[0]
    return [*found, (before, text[start:])]


def _goes_on(before: str, after: str) -> bool:
    """The full stop between them ends no sentence: "no. 7", "14. March", "the 7. floor"."""
    if after[:1].isdigit():
        return _CUT_SHORT.search(before) is not None
    word = _WORD.match(after)
    if (short := re.search(r"\b\w{1,3}$", before)) and short[0][0].isupper():  # "Dr. Miller"
        return True
    small = word is None or not word[0][0].isupper() or normalize(word[0]) in month_words()
    return before[-1:].isdigit() and small


def _small() -> frozenset[str]:
    small = day_glue() | little_words() | own_words("links") | own_words("around") | own_words("places")
    return small - own_words("not")


def _tidy(head: str, tail: str) -> str:
    """What is left around a stretch that is gone; a small word that led to it goes too."""
    head, tail = head.strip(), tail.strip(" .!?\u20ac$\u00a3\u20bd\u20b4")
    small = _small()
    while not head and (first := _WORD.match(tail)) and (len(first[0]) < 3 or normalize(first[0]) in small):
        tail = tail[first.end() :].strip()
    while not tail and (last := re.search(r"\w+\W*$", head)) is not None:
        if normalize(re.sub(r"\W", "", last[0])) not in small:
            break
        head = head[: last.start()].strip()
    return " ".join(filter(None, (head, tail))).strip(" ,;:-/#+\u2116")


def _hangs_on(part: str) -> bool:
    """A part that says something only with the one before it: "or 4712"; but "and at 9" is the plan's own hour."""
    first = _WORD.match(part)
    return first is not None and normalize(first[0]) in own_words("or") and not _says_something(part)


def _says_something(text: str) -> bool:
    empty = _small() | month_words().keys() | weekday_words()
    return any(len(low) > 2 and low.isalpha() and low not in empty for low in _WORD.findall(normalize(text)))


def comes_without(
    conn: sqlite3.Connection, new: Callable[[str | None, Said], bool], caller: str, members: Collection[str], now: float
) -> list[tuple[str, str, str, list[str]]]:
    """The open plans this caller sees that come without what they have just had forgotten or kept (`new`): each one's
    id, its words as this caller was told them, what is left of these and for whom. What somebody else keeps is in
    neither."""
    found: dict[str, tuple[str, str, list[str]]] = {}
    mine = Unsaid(conn, caller, now)
    mine.all = [one for one in mine.all if not new(one.key, one.fact)]
    items = conn.execute("SELECT * FROM item WHERE state = 'open' ORDER BY id").fetchall()
    for person in members:
        theirs = Unsaid(conn, person, now)
        theirs.all = [one for one in theirs.all if new(one.key, one.fact)]
        if not theirs.all:
            continue
        for item in items:
            if not (item_visible(conn, caller, item) and item_visible(conn, person, item)):
                continue
            text = mine.item(item)
            left = theirs.item({**dict(item), "text": text})
            if left != text:
                found.setdefault(f"i{item['id']}", (text, left, []))[2].append(person)
    return [(ident, *one) for ident, one in found.items()][:SHOWN]
