"""#1153: a plan or a reminder that was set before something was forgotten, or kept from one of those it reminds, stays
due and is said without it.

The words that were set stay as they are; what a reader is told of them is made when it is told (`Unsaid.left`). So
what is put back is said again by itself, two people of one reminder may read two texts, and a wrong cut loses nothing.
A wrong cut may still make somebody miss something, so a part goes only when the text is about the fact and says what it
says: its number with the word that names it, its day, its hour, or most of its words. One word two texts share tells
nothing ("I am afraid of the dentist" takes nothing from "dentist, 9 am"), unless it is a present's."""

from __future__ import annotations

import dataclasses
import functools
import itertools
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
_A_YEAR = re.compile(r"(?:19|20)\d\d")
# so called it tells by itself, whatever the text is about, for the plan may be in another language than the fact
BY_ITSELF = {"room", "floor", "gate", "seat", "platform", "locker"}
SURELY = 6  # a number of so many digits is no other one by chance, round or not


class _Unsaid(NamedTuple):
    fact: Said  # its days written in full, as a text's are to be compared with it (`_days_in_full`)
    said: Said  # as it is
    kept: bool  # by another: it takes nothing from what the reader asked for in their own words
    thing: frozenset[str]  # the words of what it is about, but for a person of the family: they never go by themselves
    about: frozenset[str]  # the same without a person's name: "the passport of Felix" is about the passport
    words: tuple[frozenset[str], ...]  # the telling words of its statement and of its quote
    says: tuple[frozenset[str], ...]  # those that say it: neither the thing nor a person
    whose: frozenset[str]  # the people it names: a text that names neither them nor the thing is about something else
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
        persons = conn.execute("SELECT name FROM entity WHERE type IN ('person', 'pet') ORDER BY id")
        self.persons = tuple(str(row[0]) for row in persons)
        self.all = [found for one in gone(conn, person, now) if (found := self._of(one)) is not None]

    def _of(self, one: One) -> _Unsaid | None:
        row = self.conn.execute("SELECT name, aliases FROM entity WHERE id = ?", (one.thing,)).fetchone()
        about = () if row is None else (str(row["name"]), *json.loads(row["aliases"] or "[]"))
        kept = one.how != FORGOTTEN
        found = of_said(one.fact, about, self.names, kept=kept, since=one.since, key=one.key, papers=one.how != PRIVATE,
                        persons=self.persons)  # fmt: skip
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
        left = text
        for one in self._of_text(text, at, own=own, paper=paper):
            left = without(left, one, self.names, about_it=fact is not None and one.key == fact)
        return left

    def _of_text(self, text: str, at: float, *, own: bool, paper: bool) -> list[_Unsaid]:
        words = _begin(text)
        return [
            one
            for one in self.all
            if not (one.since < at or (own and one.kept) or (paper and not one.papers) or not one.marks & words)
        ]

    def of_item(self, item: sqlite3.Row | Mapping[str, Any]) -> list[_Unsaid]:
        """What the plan's text says of all that."""
        text, source, fact = str(item["text"]), item["source"], item["fact_key"]
        those = self._of_text(text, _set_at(item), own=self._theirs(item, source), paper=source == "document")
        return [
            one
            for one in those
            if without(text, one, self.names, about_it=fact is not None and one.key == fact) != text
        ]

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
        at, source, fact, own = _set_at(row), None, None, row["created_by"] == self.person
        if item is not None:
            source, fact = item["source"], item["fact_key"]
            at = min(at, _set_at(item)) if item["text"] == row["text"] else at
            same = item["text"] == row["text"]  # "remind me too" gives nobody the words of another's plan
            own = item["created_by"] == self.person and (own or same)
        own = own and source in (None, "person")
        return self.left(str(row["text"]), at, own=own, paper=source == "document", fact=fact)

    def _theirs(self, row: sqlite3.Row | Mapping[str, Any], source: str | None) -> bool:
        return row["created_by"] == self.person and source in (None, "person")


def _set_at(row: sqlite3.Row | Mapping[str, Any]) -> float:
    return float(row["created_at"] if row["text_at"] is None else row["text_at"])


@functools.lru_cache(maxsize=4096)
def of_said(
    fact: Said, about: tuple[str, ...], names: tuple[str, ...], *, kept: bool = False, since: float = 0.0,
    key: str | None = None, papers: bool = True, persons: tuple[str, ...] = (),
) -> _Unsaid:  # fmt: skip
    """All that is asked of a fact again and again, worked out once."""
    said = fact
    full = {of: _days_in_full(getattr(fact, of))[0] for of in ("statement", "quote")}
    fact = dataclasses.replace(fact, **full)
    words = tuple(_tellings(text, names) for text in (fact.statement, fact.quote))
    thing = frozenset().union(*(_tellings(name, names) for name in about))
    written = set(_WORD.findall(f"{fact.statement} {fact.quote}"))  # "dentist" may be of the type person
    people = {low for name in persons for low in _WORD.findall(normalize(name)) if low not in written}
    says = tuple(
        frozenset(word for word in some if len(word) > 2 and not _in(word, thing | people)) - own_words("links")
        for some in words
    )
    whose = frozenset(word for some in words for word in some if _in(word, people))
    units = {word_after(text, one.end) for text in (fact.statement, fact.quote) for one in _found(text)} - {""}
    units |= {word for some in words for word in some if kinds_of(word) or is_number_word(word)}
    present = kept and of_a_present(fact.statement, next(iter(about), None), fact.quote, "", names)
    everyday = common_words() | little_words() | day_glue()
    marks = [word for word in _WORD.findall(normalize(f"{fact.statement} {fact.quote}")) if word not in everyday]
    marks += [fact.value or "", *about]
    only_of = frozenset(word for word in thing if not _in(word, people)) if any(says) else thing
    return _Unsaid(
        fact,
        said,
        kept,
        thing,
        only_of,
        words,
        says,
        whose,
        frozenset(units - thing - _small()),
        present,
        since,
        key,
        _begin(" ".join(marks)),
        papers,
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
    full, spelled = _days_in_full(text, one)
    left = _without(full, one, names, about_it=about_it)
    if left == full:
        return text
    for day, written in spelled:  # another day stays as it was written
        left = re.sub(rf"(?<![\w-]){re.escape(day)}(?![\w-])", written, left, count=1)
    return left


def _without(text: str, one: _Unsaid, names: tuple[str, ...], *, about_it: bool) -> str:
    about_it = about_it or _is_about(text, one, names)
    parts, tells, named = _parts(text), _tells_words(text, one, names), bool(_thing_in(text, one))
    kept: list[tuple[str, str]] = []
    cut = denied = changed = False  # the part before was
    for before, part in parts:
        if cut and part and _hangs_on(part, denied):  # "(or 4712)", after "code 4711"
            continue
        left, denied = _less(part, one, names, about_it=about_it, tells=tells, named=named)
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
    if any(_in(word, said) for word in one.about):
        return True
    its = frozenset().union(*one.says) - one.units
    shared = sum(_in(word, said) for word in its)
    return shared > 1 or (shared == 1 and not any(_in(word, frozenset().union(*one.words)) for word in one.about))


def _tells_words(text: str, one: _Unsaid, names: tuple[str, ...]) -> bool:
    """Whether a text says most of what a fact without a number or a day says; of a present, a word of it."""
    fact, said = one.fact, _tellings(text, names)
    if one.present:
        return any(_in(word, said) for some in one.words for word in some)
    if (fact.value is not None or _found(fact.quote)) and not one.kept:
        return False
    named = any(_in(word, said) for word in one.whose | one.thing)
    if one.whose and not named:  # "Ann likes milk and bread" is not told by "buy milk and bread"
        return False
    its = [some - one.units for some in one.says]
    return any(
        _shared(some, said, few=_is_few(len(some), one)) > len(some) / 2
        and (len(said) > 1 if len(some) == 1 else named or not one.thing)
        for some in its
        if some
    )


def _is_few(words: int, one: _Unsaid) -> bool:
    """So few words that one in another form is no sign of the fact: "the teacher called" is not "call the teacher". Of
    what somebody keeps two are enough."""
    return words < (2 if one.kept else 3)


def _shared(words: Collection[str], others: Collection[str], *, few: bool) -> int:
    """How many of the words are among the others, in any form or, when they are few, in the very same."""
    return sum(word in others if few else _in(word, others) for word in words)


def _less(
    part: str, one: _Unsaid, names: tuple[str, ...], *, about_it: bool, tells: bool, named: bool
) -> tuple[str, bool]:
    """A part of a text without what tells the fact, and whether that was denied there ("not in room 7"): then what
    denies it goes too, and so does a further number that belongs to it ("room 7 or 8"). Of a quantity that is limited
    or comes with another, only the thing's name stays, when the text has it (`named`): half a dose is a wrong one."""
    if tells and _is_its_words(part, one, names):
        return "" if one.present else _with_its_time(part, one), False
    if not _says_value(part, one, names, about_it):
        return part, False
    words, its = list(_WORD.finditer(part)), set(_WORD.findall(normalize(f"{one.fact.quote} {one.fact.value or ''}")))
    its = {word for word in its if any(ch.isdigit() for ch in word)} or its
    found = None
    for many in range(1, len(words) + 1):
        for first in range(len(words) - many + 1):
            if not any(_same_figure(word[0], its) for word in words[first : first + many]):
                continue
            start, end = _with_its_names(words, first, first + many, one)
            start, end = _with_the_whole_day(words, start, end, one)
            left = _tidy(part[: words[start].start()], part[words[end - 1].end() :])
            if left != part and not _says_value(left, one, names, about_it):
                found = found or (start, end)
        if found is not None:
            break
    if found is None:
        return _thing_in(part, one), False
    start, end = found
    denied, more = _denied(words, start, one), _belongs_to_it(words, start, end, one)
    if (denied is not None or more is not None) and _is_quantity(one):
        if named:
            return _thing_in(part, one), denied is not None
    else:
        start, end = start if denied is None else denied, end if more is None else more
    left = _tidy(part[: words[start].start()], part[words[end - 1].end() :])
    if _says_something(left):
        return left, denied is not None
    fact = one.fact
    a_day = (fact.kind or "").startswith("date") or _says_when(fact.quote if fact.value is None else fact.value)
    own_day = _day_of(fact) or (0, 0)
    another = {day for _, day in _days_named(left) - {own_day}}  # the plan's own, but in "from 18 to 20 January"
    if not own_day[0] and any(not number.hour for number in _found(fact.quote)):
        another = set()  # with no date beside the fact, "18 January" may be its own "the 18th"
    a_day = a_day and (not another or (own_day[1] not in another and str(own_day[1]) in _WORD.findall(left)))
    if denied is not None or a_day or not _says_when(left) or _counts_more(left, one):
        return "", denied is not None
    if not start:
        left = part[words[end - 1].end() :].strip(" ,;:-/.")  # "until Monday" is another day than "Monday"
    return left, False


def _counts_more(left: str, one: _Unsaid) -> bool:
    """A number that is no hour and no day is still there: the "1" of "2 pills at 9 and 1 at 20"."""
    words = list(_WORD.finditer(_A_DATE.sub(" ", left)))
    return _is_quantity(one) and any(
        word[0][0].isdigit() and not (at and normalize(words[at - 1][0]) in day_glue()) for at, word in enumerate(words)
    )


def _with_the_whole_day(words: Sequence[re.Match[str]], start: int, end: int, one: _Unsaid) -> tuple[int, int]:
    """No half of the fact's day stays: the "on 18" of "on 18 January at 9:30", nor the "January" of it. Of its hour on
    another day only the hour goes: that day is the plan's own."""
    low = [normalize(word[0]) for word in words]
    its = _day_of(one.fact) or (0, 0)
    for month in (at for at, word in enumerate(low) if month_words().get(word) == its[0]):
        beside = (at for at in (month - 1, month + 1) if 0 <= at < len(low))
        day = next((at for at in beside if low[at].lstrip("0") == str(its[1])), -1)
        first, last = min(day, month), max(day, month) + 1
        if day >= 0 and start <= last and first <= end:
            start, end = min(start, first), max(end, last)
            while start and low[start - 1] in weekday_words() | _small():
                start -= 1
            return start, end
    another = start and low[start] in month_words() and low[start - 1].isdigit()
    return (start + 1 if another else start), end


def _days_named(text: str) -> set[tuple[int, int]]:
    """The days a text names by their month's word: each one's month and day."""
    low = [normalize(word) for word in _WORD.findall(text)]
    return {
        (month_words()[month], int(day))
        for pair in itertools.pairwise(low)
        for month, day in (pair, pair[::-1])
        if month in month_words() and day.isdigit() and 0 < int(day) < 32
    }


def _day_of(fact: Said) -> tuple[int, int] | None:
    """The month and the day of a fact's date, of one year or of every year."""
    its = re.fullmatch(r"(?:\d{4}|-)-(\d\d)-(\d\d)", (fact.value or "").strip())
    return (int(its[1]), int(its[2])) if its is not None and (fact.kind or "").startswith("date") else None


def _is_quantity(one: _Unsaid) -> bool:
    """Its number counts something, and is no name of a place."""
    fact = one.fact
    dated = (fact.kind or "").startswith("date")
    field = _WORD.findall(normalize((fact.kind or "").partition(":")[2]))
    its = {kind for number in _found(fact.quote) for text in (fact.statement, fact.quote)
           for kind in kinds(text, number.whole)}.union(*map(kinds_of, field))  # fmt: skip
    return not dated and not its


def _denied(words: Sequence[re.Match[str]], start: int, one: _Unsaid) -> int | None:
    """Where a "not" begins that is about this very number: "not in room 7", "never more than 2 pills". Not that of
    "do not forget the card for the dentist in room 7"."""
    between, limited = 0, False
    for at in range(start - 1, -1, -1):
        low = normalize(words[at][0])
        if low in own_words("not"):
            more = at and normalize(words[at - 1][0]) in own_words("limit")  # "no longer", as other languages say it
            return at - 1 if more else at
        if _in(low, one.thing):
            break
        limited = limited or low in own_words("limit")
        between += low not in _small() and not kinds_of(low) and low not in own_words("limit")
        if between > limited:  # "do not take more than 2"
            break
    return start if limited and _is_quantity(one) else None  # "at most 2 pills"


def _belongs_to_it(words: Sequence[re.Match[str]], start: int, end: int, one: _Unsaid) -> int | None:
    """Where a further number ends that belongs to the one that goes: "or 8", "/8", "but room 9", "and 1 in the
    evening". An hour ("at 9") and the number of something else ("Felix from room 3", "20 euro") do not."""
    text = words[0].string
    its_kinds = frozenset().union(*(kinds_of(word[0]) for word in words[start:end]))
    units = {normalize(word[0]) for word in words[start:end]} | one.units
    glue = label = away = joined = other = False
    for at in range(end, len(words)):
        low = normalize(words[at][0])
        if low[0].isdigit():
            after = normalize(words[at + 1][0]) if at + 1 < len(words) else ""
            alike = not after or after in units or after in _small()
            hour = _HOUR.match(text, words[at].start()) is not None
            if hour or (glue and not label) or (away and not (_is_quantity(one) and joined and alike)):
                return None
            return at + 1 if alike or label or (other and not _is_quantity(one)) else None
        other = other or low in own_words("or") | own_words("not")
        joined = low in own_words("or") | own_words("not") | little_words() or len(low) == 1  # "and" may be one letter
        joined = joined and low not in day_glue()
        glue = low in day_glue() or (glue and not joined)
        label = label or bool(kinds_of(low) & its_kinds)
        away = away or not (joined or glue or label)
    return None


def _same_figure(word: str, its: Collection[str]) -> bool:
    low = normalize(word)
    ended = re.fullmatch(r"(\d+)([^\W\d_]+)", low)  # "18th"
    low = ended[1] if ended is not None and ended[2] in _endings() else low
    return low in its or (
        low.isdigit()
        and any(
            one.lstrip("0") == low.lstrip("0") or low in one or (len(one) >= TELLING_DIGITS and one in low)
            for one in its
        )
    )


def _is_its_words(part: str, one: _Unsaid, names: tuple[str, ...]) -> bool:
    said = _tellings(part, names)
    if one.present:
        its = frozenset().union(*one.words)
        shared = frozenset(word for word in said if _in(word, its))
        gift = any(_in(word, one.thing) for word in shared)
        return gift or (bool(shared) and shared == said and min(map(len, one.words)) < 3)
    its = frozenset().union(*one.says) - one.units
    more = frozenset(word for word in said if not _in(word, one.thing))
    many = _shared(more, its, few=_is_few(min(map(len, filter(None, one.says)), default=0), one))
    return many > 0 and (len(more) - many) * 2 < many


def _with_its_time(part: str, one: _Unsaid) -> str:
    """The name of the thing, and the part's own day or hour that is none of the fact's: "parcel before 18:00"."""
    thing, its = _thing_in(part, one), {number.whole for number in _found(one.fact.quote)}
    spans = [day.span() for day in _A_DATE.finditer(part)]
    spans += [(one.start, one.end) for one in _found(part) if one.whole not in its]
    times = []
    for start, end in sorted(set(spans)):
        led = re.search(r"((?:\b[^\W\d_]+\s+)+)$", part[:start])
        words = led[1].split() if led else []
        few = next((at for at, word in enumerate(reversed(words)) if normalize(word) not in _small()), len(words))
        if few:  # "at 9", "before 18:00"; not "2 parcels"
            times.append(" ".join([*words[len(words) - few :], part[start:end]]))
        elif _HOUR.fullmatch(part[start:end]) or _A_DATE.fullmatch(part[start:end]):
            times.append(part[start:end])
    return " ".join(filter(None, [thing, *times]))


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


def _says_value(part: str, one: _Unsaid, names: tuple[str, ...], about_it: bool) -> bool:
    """Whether the part says the fact's number, day or value."""
    fact = one.fact
    dated = (fact.kind or "").startswith("date")
    timed = about_it and _is_of_it(part, one, names)
    if dated and timed and not _is_a_limit(part, fact) and (_names_its_day(part, fact) or _within(fact.quote, part)):
        return True
    value = fact.quote if dated or fact.value is None else fact.value
    its = _found(value)
    if not its:
        return about_it and not dated and fact.value is not None and _within(value, part)
    if not dated and any(
        _one_number(mine, other) and len(mine) >= SURELY
        for mine in long_numbers(part)[0]
        for other in long_numbers(value)[0]
    ):
        return True
    return any(
        _same_number(part, number, one, timed if number.hour else about_it, one_value=len(its) == 1)
        for number in _found(part)
        if any(number.whole == other.whole and number.hour == other.hour for other in its if not dated or other.hour)
    )


def _is_of_it(part: str, one: _Unsaid, names: tuple[str, ...]) -> bool:
    """A day or an hour is the thing's where the part names it or nothing else: not in "pick up Felix at 15:30"."""
    its = one.thing.union(*one.words)
    said = _tellings(part, names)
    other = said - _endings() - own_words("of_month")  # an ending of a day is no other thing
    return not other or any(_in(word, its) for word in said)


def _is_a_limit(part: str, fact: Said) -> bool:
    """ "Pay for swimming by 18 January" says another day than "swimming is on 18 January"."""
    by, days = own_words("by"), weekday_words() | month_words().keys()
    if by & set(_WORD.findall(normalize(f"{fact.statement} {fact.quote}"))):
        return False
    hours = {number.start for number in _found(part) if number.hour}
    words = [(normalize(word[0]), word.start()) for word in _WORD.finditer(part)]
    for at, (word, _) in enumerate(words):
        if word in by:  # of a day only: "by the 18th" is one, "drop by the dentist on the 18th" is none
            its, start = next((one for one in words[at + 1 :] if one[0] not in _small()), ("", -1))
            if its in days or (its[:1].isdigit() and start not in hours):
                return True
    return False


def _same_number(part: str, number: _Number, one: _Unsaid, about_it: bool, *, one_value: bool) -> bool:
    """The number stands for the same: it is long and not round, or a room's as in the fact, or the text is about the
    thing and names the number alike. An hour of the same thing needs no name."""
    fact = one.fact
    if number.hour:
        return about_it
    field = _WORD.findall(normalize((fact.kind or "").partition(":")[2])) if one_value else []
    texts = (fact.statement, fact.quote)
    its_kinds = {kind for text in texts for kind in kinds(text, number.whole)}.union(*map(kinds_of, field))
    there = kinds_of(word_before(part, number.start)) | (kinds_of(word_after(part, number.end)) & AFTER_IT)
    if there & its_kinds and (about_it or there & BY_ITSELF):
        return True
    names = {name for text in texts for its in _found(text) if its.whole == number.whole for name in _labels(text, its)}
    here = _labels(part, number)
    alike = any(_same_word(mine, name) for mine in here for name in names.union(field))
    long = (
        len(number.whole) >= TELLING_DIGITS and not number.whole.endswith("00") and not _A_YEAR.fullmatch(number.whole)
    )
    return (about_it and (alike or long)) or (long and (alike or not here or len(number.whole) >= SURELY))


def _leads(word: re.Match[str]) -> bool:
    """A small word of one or two letters that leads to a number, not a name ("Dr Li") nor a thing ("bring ID to"); the
    "no" of "no. 7" is not a "not"."""
    low, short = normalize(word[0]), word.string[word.end() :][:1] == "."
    small = low.isalpha() and (word[0].islower() or short) and len(low) < 3
    return small and (low not in own_words("not") or short)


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
        if (
            low in one.units
            or low in days
            or (dated and low.isdigit())
            or is_number_word(low)
            or kinds_of(low) & kinds_there
        ):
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
    led = False
    while start:
        word = words[start - 1]
        if belongs(start - 1) or one_number(start - 1) or normalize(word[0]) in small:
            led = led or normalize(word[0]) in small
        elif led or not _leads(word):  # "br. 7", "iz sobe 7"
            break
        else:
            led = True
        start -= 1
    return start, end


# ---- the text itself ---------------------------------------------------------------------------------------------
@functools.cache
def _endings() -> frozenset[str]:
    return frozenset(end.lstrip("-") for end in own_words("ends"))


@functools.cache
def _ended_days() -> tuple[re.Pattern[str], re.Pattern[str], re.Pattern[str]]:
    """A day with an ending: before its month ("the 18th of January"), after it, and by itself."""
    months, ends, of_month = (
        "|".join(sorted(map(re.escape, words), key=len, reverse=True))
        for words in (month_words(), _endings(), own_words("of_month"))
    )
    day, dash = r"(?<![\w.,:/-])(0?[1-9]|[12]\d|3[01])", r"[-\u2010-\u2015]?"
    return (
        re.compile(rf"{day}{dash}[^\W\d_]{{1,3}}\s+(?:of\s+)?({months})\b", re.IGNORECASE),
        re.compile(rf"\b({months})\s+(0?[1-9]|[12]\d|3[01]){dash}(?:{ends})\b", re.IGNORECASE),
        re.compile(rf"{day}(?:{dash}(?:{ends})\b(?:\s+(?:{of_month})\b)?|\s+(?:{of_month})\b)", re.IGNORECASE),
    )


def _days_in_full(text: str, one: _Unsaid | None = None) -> tuple[str, list[tuple[str, str]]]:
    """The text with "18 January" for "the 18th of January" (#1199), and for "the 18th" when that is the fact's day; and
    each such day beside how it was written."""
    if not any(ch.isdigit() for ch in text):
        return text, []
    spelled: list[tuple[str, str]] = []

    def full(day: str, written: str) -> str:
        spelled.append((day, written))
        return day

    before, after, alone = _ended_days()
    text = before.sub(lambda found: full(f"{found[1]} {found[2]}", found[0]), text)
    text = after.sub(lambda found: full(f"{found[1]} {found[2]}", found[0]), text)
    its = None if one is None else _day_of(one.fact)
    if one is None or its is None:
        return text, spelled
    month = next(word for word, number in month_words().items() if number == its[0])

    def its_day(found: re.Match[str]) -> str:
        its_own = int(found[1]) == its[1] and _is_a_day(text[: found.start()], text[found.end() :], one)
        return full(f"{its[1]} {month}", found[0]) if its_own else found[0]

    return alone.sub(its_day, text), spelled


def _is_a_day(before: str, after: str, one: _Unsaid) -> bool:
    """What stands beside "the 18th" makes it no floor and no end of a span: nothing follows, an hour, or the thing
    itself."""
    part = _BETWEEN.split(after, maxsplit=1)[0]
    if kinds_of(word_before(before, len(before))):  # "room 18th"
        return False
    small = _small() | weekday_words()
    follows = [normalize(word[0]) for word in _WORD.finditer(part) if normalize(word[0]) not in small]
    if not follows or _in(follows[0], one.thing):
        return True
    return follows[0].isdigit() and not (follows[1:] and follows[1] in month_words().keys() | _endings())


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
    small |= own_words("from") | own_words("to") | own_words("by")
    return small - own_words("not")


def _tidy(head: str, tail: str) -> str:
    """What is left around a stretch that is gone; a small word that led to it goes too."""
    head, tail = head.strip(), tail.strip(" .!?\u20ac$\u00a3\u20bd\u20b4")
    small = _small()
    while (
        not head
        and (first := re.match(r"([^\W\d_]+)(?!\w)(?!\s*\d)", tail)) is not None  # but "on the 2nd floor" stays
        and (len(first[0]) < 3 or normalize(first[0]) in small)
    ):
        tail = tail[first.end() :].strip()
    while not tail and (last := re.search(r"\w+\W*$", head)) is not None:
        if normalize(re.sub(r"\W", "", last[0])) not in small:
            break
        head = head[: last.start()].strip()
    return " ".join(filter(None, (head, tail))).strip(" ,;:-/#+\u2116")


def _hangs_on(part: str, denied: bool) -> bool:
    """A part that says something only with the one before it: "or 4712", and "but in 9" after "not in room 7"; else
    "and at 9" is the plan's own hour."""
    first = _WORD.match(part)
    if first is None or _says_something(part[first.end() :]):
        return False
    low = normalize(first[0])
    return low in own_words("or") or (
        denied and low not in day_glue() and not kinds_of(low) and not _says_something(part)
    )


def _says_when(text: str) -> bool:
    """Of "room 7 at 9:30" the "at 9:30" is the plan's own hour."""
    words = _WORD.findall(normalize(text))
    led = any(word in day_glue() and after[0].isdigit() for word, after in itertools.pairwise(words))
    return led or _A_DATE.search(text) is not None or not (month_words().keys() | weekday_words()).isdisjoint(words)


def _says_something(text: str) -> bool:
    empty = _small() | month_words().keys() | weekday_words()
    more = empty | own_words("not") | own_words("or") | own_words("ends") | common_words()
    return any(
        low.isalpha() and (low not in empty if len(low) > 2 else len(low) == 2 and low not in more)  # "CT", "ID"
        for low in _WORD.findall(normalize(text))
    )


def said_anew(
    conn: sqlite3.Connection, item: Mapping[str, Any], said: Sequence[str], caller: str, members: Collection[str],
    now: float,
) -> bool:  # fmt: skip
    """Whether the words of a plan, as `caller` has just given them, count from now: all in them that somebody is not
    told any more is what the caller is not told either, and says again in their own message. Else an "and milk too"
    would tell the others what the plan has said without it."""
    mine = Unsaid(conn, caller, now)
    lost = [one.said for one in mine.all]
    hidden = [one for person in members for one in Unsaid(conn, person, now).of_item(item)]
    return bool(hidden) and all(
        one.said in lost and any(without(text, one, mine.names, about_it=True) != text for text in said)
        for one in hidden
    )


def with_what_is_kept(conn: sqlite3.Connection, before: Mapping[str, Any], text: str, caller: str, now: float) -> str:
    """The new text of a plan, with what another keeps in the old one and `caller` was not shown. They could not
    know that their "bring the card too" takes it out."""
    mine = Unsaid(conn, caller, now)
    for one in mine.of_item(before):
        if not one.kept or _has_another(text, one):
            continue
        for _, part in _parts(str(before["text"])):
            left = without(part, one, mine.names, about_it=True) if part else part
            if left == part:
                continue
            at = re.search(rf"(?<!\w){re.escape(left)}(?!\w)", text) if left else None
            if at is not None:
                text = text[: at.start()] + part + text[at.end() :]
            elif not left and part not in text:
                text = f"{text.rstrip(' .')}. {part}"
    return text


def _has_another(text: str, one: _Unsaid) -> bool:
    """The new text gives a new number of the same kind: "room 9" takes the place of the room 7 it was."""
    its = {kind for said in (one.fact.statement, one.fact.quote) for number in _found(said)
           for kind in kinds(said, number.whole)}  # fmt: skip
    return any(kinds(text, number.whole) & its for number in _found(text))


def comes_without(
    conn: sqlite3.Connection, new: Callable[[str | None, Said], bool], caller: str, members: Collection[str], now: float
) -> list[tuple[str, str, str, list[str]]]:
    """The open plans this caller sees that come without what they have just had forgotten or kept (`new`): each one's
    id, its words as this caller was told them, what is left of these and for whom. What somebody else keeps is in
    neither."""
    found: dict[str, tuple[str, str, list[str]]] = {}
    mine = Unsaid(conn, caller, now)
    mine.all = [one for one in mine.all if not new(one.key, one.said)]
    items = conn.execute("SELECT * FROM item WHERE state = 'open' ORDER BY id").fetchall()
    for person in members:
        theirs = Unsaid(conn, person, now)
        theirs.all = [one for one in theirs.all if new(one.key, one.said)]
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
