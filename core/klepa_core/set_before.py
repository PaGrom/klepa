"""#1153: a plan or a reminder that was set before something was forgotten, or kept from one of those it reminds, stays
due and is said without it.

The words that were set stay as they are; what a reader is told of them is made when it is told (`Unsaid.left`). So
what is put back is said again by itself, two people of one reminder may read two texts, and a wrong cut loses nothing.
What goes is as little as tells it: a number or a day with the words that name it, else the part of the sentence. The
name of the thing stays where it is no secret, for nobody may miss the dentist because the room was forgotten."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Collection, Mapping, Sequence
from typing import Any, NamedTuple

from .called import called
from .knowledge import TELLING_DIGITS, Said, _backs, normalize
from .locale import birth_words, common_words, day_glue, little_words, month_words, own_words, weekday_words
from .matters import item_visible
from .no_longer import FORGOTTEN, PRIVATE, One, _numbers, gone
from .not_told import _names_its_day
from .still_says import (
    _A_RUN,
    SHOWN,
    _beside,
    _called_so,
    _figures,
    _one_label,
    _one_number,
    _one_word,
    _telling,
    _within,
    gives_away,
    long_numbers,
)

NO_WORDS = (
    "its words are gone: somebody had them forgotten or keeps them. Say that something is set for this time and who "
    "set it, that you can no longer say what it is, and nothing of why; guess nothing"
)
_WORD = re.compile(r"\w+")
# where one part of a text ends and the next begins; not after a number ("14. March"), nor inside one ("89,90")
_BETWEEN = re.compile(r"\s*(?:[,;:]\s+|(?<!\d)[.!?\u2026]+\s+|\s[-\u2010-\u2015]\s|[()\n])\s*")


class _Unsaid(NamedTuple):
    fact: Said
    kept: bool  # by another: one word of it tells; but it takes nothing from what the reader asked for themselves
    thing: tuple[str, ...]  # the names of what it is about, where they may be said
    since: float
    key: str | None
    before: str = ""  # what else the reader knows of by name: no word of a secret
    marks: frozenset[str] = frozenset()  # how its words begin: a text with none of them does not tell it
    papers: bool = True  # whether it goes out of what a paper said too: not when only its keeper ever said it


class Unsaid:
    """What one reader is not to be told any more, for the texts of plans and reminders."""

    def __init__(self, conn: sqlite3.Connection, person: str, now: float) -> None:
        self.conn, self.person = conn, person
        self.names = tuple(str(row[0]) for row in conn.execute("SELECT name FROM member"))
        hidden = gone(conn, person, now)
        self.known = "" if not hidden else self._things({one.key for one in hidden if one.key is not None})
        self.all = [found for one in hidden if (found := self._of(one)) is not None]

    def _of(self, one: One) -> _Unsaid | None:
        row = self.conn.execute("SELECT name, aliases, space_id FROM entity WHERE id = ?", (one.thing,)).fetchone()
        open_to_them = row is not None and row["space_id"] in ("shared", f"personal:{self.person}")
        detail = one.fact.value is not None or bool(_figures(one.fact.quote))  # and not that there is such a thing
        may = one.how == FORGOTTEN or (open_to_them and detail)
        names = () if row is None or not may else (str(row["name"]), *json.loads(row["aliases"] or "[]"))
        found = _Unsaid(
            one.fact, one.how != FORGOTTEN, names, one.since, one.key, self.known, _marks(one.fact), one.how != PRIVATE
        )
        return None if self._known(one, found) else found

    def _things(self, hidden: Collection[str]) -> str:
        """The names of the things the reader is still told something of, theirs or the family's: a line each."""
        rows = self.conn.execute(
            "SELECT name, aliases FROM entity e WHERE space_id IN ('shared', :own) AND EXISTS (SELECT 1 FROM fact f "
            "WHERE f.entity_id = e.id AND f.space_id IN ('shared', :own) AND f.superseded_by IS NULL "
            "AND f.status != 'hidden' AND f.key NOT IN (SELECT value FROM json_each(:hidden)))",
            {"own": f"personal:{self.person}", "hidden": json.dumps(sorted(hidden))},
        ).fetchall()
        return "\n".join(name for row in rows for name in (str(row["name"]), *json.loads(row["aliases"] or "[]")))

    def _known(self, one: One, unsaid: _Unsaid) -> bool:
        """The reader has it all the same, theirs or the family's: told anew, or never the only fact that says so."""
        rows = self.conn.execute(
            "SELECT statement, quote, entity_id FROM fact WHERE space_id IN ('shared', ?) AND superseded_by IS NULL "
            "AND status != 'hidden' AND key IS NOT ? AND (entity_id = ? OR statement = ? OR quote = ?)",
            (f"personal:{self.person}", one.key, one.thing, one.fact.statement, one.fact.quote),
        ).fetchall()
        its = (one.fact.statement, one.fact.quote)
        return any(
            row["statement"] in its or _tells(str(row["statement"]), unsaid._replace(kept=False), self.names)
            for row in rows
        )

    def left(self, text: str, at: float, *, own: bool = False, paper: bool = False) -> str:
        """The text, set at that time, without it; "" when nothing is left that says anything. `own`: the reader's own
        words, which only a forgetting takes something from. `paper`: a document said it to all who may read it, and
        what another says for themselves alone was never in there."""
        cut = [one for one in self.all if one.since >= at and not (own and one.kept) and not (paper and not one.papers)]
        words = _begin(text)
        cut = [one for one in cut if not one.marks or one.marks & words]
        parts, was = _parts(text), text
        for one in cut:
            parts = [(before, _without(part, one, self.names)) for before, part in parts]
        if [part for _, part in parts] == [part for _, part in _parts(was)]:
            return text
        kept = [(before, part) for before, part in parts if part]
        left = "".join((before if at else "") + part for at, (before, part) in enumerate(kept))
        left += ")" * (left.count("(") - left.count(")"))
        return left if _says_something(left) else ""

    def item(self, item: sqlite3.Row | Mapping[str, Any]) -> str:
        """What this reader is told of a plan's text."""
        source = item["source"]
        return self.left(str(item["text"]), _set_at(item), own=self._theirs(item, source), paper=source == "document")

    def reminder(self, row: sqlite3.Row) -> str:
        """The same of a reminder's. One set later with the plan's words has them from the plan."""
        item = self.conn.execute("SELECT * FROM item WHERE id = ?", (row["item_id"],)).fetchone()
        at, source = _set_at(row), None if item is None else item["source"]
        if item is not None and item["text"] == row["text"]:
            at = min(at, _set_at(item))
        return self.left(str(row["text"]), at, own=self._theirs(row, source), paper=source == "document")

    def _theirs(self, row: sqlite3.Row | Mapping[str, Any], source: str | None) -> bool:
        return row["created_by"] == self.person and source in (None, "person")


def _marks(fact: Said) -> frozenset[str]:
    everyday = common_words() | _small()
    said = [word for word in _WORD.findall(normalize(f"{fact.statement} {fact.quote}")) if word not in everyday]
    return _begin(" ".join((*said, fact.value or "", (fact.kind or "").partition(":")[2])))


def _begin(text: str) -> frozenset[str]:
    """How its words begin, and that it has a number: two forms of a word begin with the same two letters."""
    words = _WORD.findall(normalize(text))
    return frozenset("0" if any(ch.isdigit() for ch in word) else word[:2] for word in words)


def _set_at(row: sqlite3.Row | Mapping[str, Any]) -> float:
    return float(row["created_at"] if row["text_at"] is None else row["text_at"])


def _parts(text: str) -> list[tuple[str, str]]:
    """The parts of a text, each with what stands before it."""
    found, start, before = [], 0, ""
    for mark in _BETWEEN.finditer(text):
        found.append((before, text[start : mark.start()]))
        start, before = mark.end(), mark[0]
    return [*found, (before, text[start:])]


def _small() -> set[str]:
    return set(day_glue() | little_words() | own_words("links") | own_words("around"))


def _says_something(text: str) -> bool:
    empty = _small() | month_words().keys() | weekday_words()
    return any(len(low) > 2 and low.isalpha() and low not in empty for low in _WORD.findall(normalize(text)))


def _tells(part: str, one: _Unsaid, names: Collection[str]) -> bool:
    fact = one.fact
    if _says_value(part, fact):
        return True
    said = {normalize(word) for word in gives_away(part, one.before, fact, (*names, *one.thing))} - own_words("you")
    said = {word for word in said if not word.startswith(tuple(birth_words()))}  # everybody has a birthday
    if one.kept or not said:
        return bool(said)
    if fact.value is not None or _figures(fact.quote):  # the thing may be named, and so may what else is said of it
        return False
    telling = {low for _, low in _telling(part, (*names, *one.thing))}
    return len(said) > 1 or all(any(_one_word(low, word) for word in said) for low in telling)


def _says_value(part: str, fact: Said) -> bool:
    if _names_its_day(part, fact):
        return True
    if (fact.kind or "").startswith("date"):
        return _within(fact.quote, part)
    value = fact.quote if fact.value is None else fact.value
    figures = _figures(value)
    if not figures:
        return fact.value is not None and _within(value, part)
    if any(len(one) >= TELLING_DIGITS - 1 for one in set(_numbers(value)) & set(_numbers(part))):  # "89,90", "15:30"
        return True
    if any(_one_number(one, other) for one in long_numbers(part)[0] for other in long_numbers(value)[0]):
        return True
    long = sum(ch.isdigit() for ch in figures) >= TELLING_DIGITS
    return (long and _backs(part, fact.kind, value)) or _called_so(part, fact)


def _without(part: str, one: _Unsaid, names: Collection[str]) -> str:
    """A part of a text without what tells it: a number or a day goes with the words that name it, when what stands
    around it says something; else all of the part goes."""
    if not part or not _tells(part, one, names):
        return part
    if not _says_value(part, one.fact):
        return ""
    words, its = list(_WORD.finditer(part)), _its_numbers(one.fact)
    for many in range(1, len(words)):
        for first in range(len(words) - many + 1):
            if not its & {normalize(word[0]) for word in words[first : first + many]}:
                continue
            start, end = _with_its_names(words, first, first + many, one, names)
            left = " ".join(filter(None, (part[: words[start].start()].strip(), part[words[end - 1].end() :].strip())))
            left = left.lstrip(".!? ").strip(" ,;:-/#+\u2116")
            if _says_something(left) and not _tells(left, one, names):
                return left
    return ""


def _its_numbers(fact: Said) -> set[str]:
    return set(_figures(normalize(f"{fact.quote} {fact.value or ''}")).split())


def _with_its_names(
    words: Sequence[re.Match[str]], start: int, end: int, one: _Unsaid, names: Collection[str]
) -> tuple[int, int]:
    """The stretch with the words beside it that belong to it: "in the room 7", "89,90 euro", "Monday, 18 January"."""
    fact = one.fact
    its = _beside(fact.quote, _its_numbers(fact)) | _beside(fact.statement, _its_numbers(fact))
    its |= set(_WORD.findall(normalize((fact.kind or "").partition(":")[2])))
    dated = (fact.kind or "").startswith("date")
    days = month_words().keys() | weekday_words() if dated else set()

    def belongs(at: int) -> bool:
        low = normalize(words[at][0])
        if any(called(low, name) for name in (*names, *one.thing)):
            return False
        return (
            low in days
            or (dated and low.isdigit())
            or (len(low) > 2 and (low in own_words("number") or any(_one_label(low, name) for name in its)))
        )

    def one_number(at: int) -> bool:
        """The word and the next are one number: "89,90", "18.01"."""
        text, (_, first), (last, _) = words[at].string, words[at].span(), words[at + 1].span()
        between = text[first:last]
        if long and any(run.start() < first and last < run.end() for run in _A_RUN.finditer(text)):  # "0176 123 45 67"
            return True
        return words[at][0].isdigit() and words[at + 1][0].isdigit() and len(between) == 1 and between in ".,:/-"

    long = bool(long_numbers(fact.quote if fact.value is None else fact.value)[0])
    small = _small() | own_words("places")
    while end < len(words) and (belongs(end) or one_number(end - 1)):
        end += 1
    while start and (belongs(start - 1) or one_number(start - 1) or normalize(words[start - 1][0]) in small):
        start -= 1
    return start, end


def comes_without(
    conn: sqlite3.Connection, keys: Collection[str], facts: Collection[Said], caller: str,
    members: Collection[str], now: float,
) -> list[tuple[str, str, str, list[str]]]:  # fmt: skip
    """The open plans this caller sees that come without what they have just had forgotten or kept: each one's id, its
    words, what is left of them and for whom."""
    found: dict[str, tuple[str, str, list[str]]] = {}
    for person in members:
        unsaid = Unsaid(conn, person, now)
        unsaid.all = [one for one in unsaid.all if one.key in keys or one.fact in facts]
        if not unsaid.all:
            continue
        for item in conn.execute("SELECT * FROM item WHERE state = 'open' ORDER BY id").fetchall():
            if not (item_visible(conn, caller, item) and item_visible(conn, person, item)):
                continue
            text, left = str(item["text"]), unsaid.item(item)
            if left != text:
                before = found.setdefault(f"i{item['id']}", (text, left, []))
                before[2].append(person)
    return [(ident, *one) for ident, one in found.items()][:SHOWN]
