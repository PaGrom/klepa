"""Klepa's memory (stage 3a): entities, facts with a checked source, each person's habits, the disclosure log.

Everything Klepa remembers lives here, in core.db, with its source, its quote, its versions and who changed it: the
model's tools call this module, and so may a dashboard later. A fact is kept only when its quote is found in its
source (a record's page, or a person's own message) and holds the fact's values. A person's word ("confirmed")
outranks what was read in a record ("extracted"): a newer record updates an extracted fact, but against a person's
word it is kept beside it as a conflict, for the person to settle (the owner, 2026-12-02). Habits of answering are
each person's own and come only from their own words.
"""

from __future__ import annotations

import contextlib
import json
import re
import sqlite3
import time
import uuid
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, tzinfo
from difflib import SequenceMatcher
from typing import TYPE_CHECKING, Any, Literal, NamedTuple

from . import held, keeping
from .called import Surnames, member_of, same_across, sounds, written_as
from .db import transaction
from .events import EventLog
from .locale import birth_words, month_words
from .privacy import PrivacyJournal
from .recurrence import REPEATS, date_parts, ends_short_month, next_date
from .search import fold, plain

if TYPE_CHECKING:
    from .forgetting import Forgetting

QUOTE_MAX = 300
ASKED_REMINDER_KINDS = "date:reminder%"  # a date someone asked to be reminded of: no deadline
HABIT_MAX = 120
HABIT_KINDS = ("language", "length", "format", "naming", "tone", "reminding")
ENTITY_TYPES = ("person", "pet", "vehicle", "place", "document", "organization", "other")
_DIGITS = re.compile(r"\d+")
_ISO_DATE = re.compile(r"(\d{4})-(\d{1,2})-(\d{1,2})")
_YEARLESS = re.compile(r"--(\d{2})-(\d{2})")  # #429: a date that comes every year, "--03-15"
_MONTHLY = re.compile(r"---(\d{2})")  # and one that comes every month, "---05"
_PARTS = re.compile(r"\d+|[^\W\d_]+")  # "15marta" is a number and a word (#472)
_BEFORE_MONTH = frozenset(  # words before a month, never before the verb "may"
    (
        "in", "of", "every", "each", "this", "next", "last", "until", "since", "for", "from", "by", "before", "after",
        "during", "till", "through",
    )
)  # fmt: skip
_PARTICLES = frozenset(("of", "the"))
_BESIDE = 2  # how many words may stand between a day and its month: "the 15th day of March"
# #624: one number as people write it: an IBAN or a card by fours; an amount with its thousands apart (by a space or an
# apostrophe; by a point or a comma only with cents after it or twice, for "1.234" may be a decimal); one with cents
_SPACE = "[ \u00a0\u202f'\u2019]"
_NUMBER = re.compile(
    r"(?P<code>(?<![A-Za-z0-9])[A-Z]{2}\d{2}(?: \d{4}){2,}(?: \d{1,4})?(?!\w| ?\d)"
    r"|(?<![\w.,])\d{4}(?: \d{4}){3}(?!\w| ?\d))"
    rf"|(?<![\w.,])(?<!\w[-/:])(?P<whole>\d{{1,3}}(?:(?:{_SPACE}\d{{3}}(?!\d))++|(?:\.\d{{3}})+(?=,\d{{1,2}}(?![\d.,]*\d))"
    r"|(?:,\d{3})+(?=\.\d{1,2}(?![\d.,]*\d))|(?:\.\d{3}){2,}|(?:,\d{3}){2,}))"
    r"(?:[.,](?P<cents>\d{1,2}))?(?![\d]|[.,/:\-]\d)"  # not the tail of a date, a time or a code
    r"|(?<![\d.,])(?P<units>\d+)[.,](?P<part>\d{1,2})(?![\d]|[.,]\d)"
    r"|(?P<plain>\d+)"
)
_PIECES = re.compile(r"(?<!\S)[-\u2212]?\d+|\d+|[^\W\d_]+")
_BROKEN = re.compile(r"(?<=[^\W\d_])-[^\S\n]*\n\s*(?=[^\W\d_])")  # a word broken at a line's end
_WORD = re.compile(r"\w+")


_MARKUP = re.compile(r"[#*`<>\[\]{}|\\]|https?:|www\.|klepa__", re.IGNORECASE)


def _plain(value: str) -> bool:
    """One line of words: no control or line-separator character, no markup, link or tool's name, not empty."""
    if not value.strip() or not _WORD.search(value):
        return False
    if any(char.isspace() and char != " " for char in value) or any(ord(char) < 32 for char in value):
        return False
    return _MARKUP.search(value) is None


class Refused(Exception):
    """A write Core does not make; its text is safe to show the model."""


@dataclass(frozen=True)
class RecordSource:
    evidence_id: str
    page: int
    text: str  # the page's text, which the caller looked up


@dataclass(frozen=True)
class MessageSource:
    chat_id: int
    message_id: int
    text: str  # the person's own message, which the caller looked up


@dataclass(frozen=True)
class MigratedSource:
    """What the old Klepa knew, moved once (stage 6): a file of it (USER.md, MEMORY.md, a person's instructions)."""

    name: str
    text: str  # that file's whole text, which the move read


Source = RecordSource | MessageSource | MigratedSource


def of_its_record(fact: str = "fact") -> str:
    """A record's facts as the record itself is seen: not what somebody kept to themselves from a shared one (#739).
    One the family had before the record was made private stays the family's."""
    return f"{fact}.space_id IN ('shared', (SELECT space_id FROM evidence WHERE id = {fact}.source_evidence_id))"


@dataclass(frozen=True)
class Said:
    """A fact of a record as it was said: whether another tells the same is asked of two of them (#739)."""

    statement: str
    quote: str
    kind: str | None = None
    value: str | None = None
    repeat: str | None = None

    def told_by(self, other: Said, *, at_a_guess: bool) -> bool:
        """Whether the other tells what this one does, whatever each calls the thing and the field: the same words, or a
        quote around this one's, or a part of it with the value still in it. `at_a_guess`: also the same value read at
        another place of the record, which may be of another thing."""
        mine, its = normalize(self.quote), normalize(other.quote)
        part = its in mine and (self.value is None or _backs(other.quote, self.kind, self.value))
        if normalize(self.statement) == normalize(other.statement) or mine in its or part:
            return True
        if not at_a_guess or self.value is None:
            return False
        telling = (self.kind or "").startswith("date") or sum(ch.isdigit() for ch in self.value) >= TELLING_DIGITS
        return (telling and _backs(other.quote, self.kind, self.value)) or (
            other.value is not None
            and (
                _value_key(self.value, self.kind) == _value_key(other.value, other.kind)
                or _same_day(self.value, other.value, self.repeat or other.repeat)
            )
        )


def _one_of_a_place(one: Said, other: Said, page: str) -> bool:
    """Whether two facts of one page are the same value at the same place, whatever each calls the thing and the
    field: it stands in what both quotes cover."""
    if (one.kind or "").partition(":")[0] != (other.kind or "").partition(":")[0]:
        return False
    if _value_key(one.value, one.kind) != _value_key(other.value, other.kind):
        return False
    mine, its = normalize(one.quote), normalize(other.quote)
    telling = (one.kind or "").startswith("date") or sum(ch.isdigit() for ch in one.value or "") >= TELLING_DIGITS
    if one.value is None or other.value is None:
        return False
    if mine == its or not telling:
        return mine == its
    text = normalize(page)
    shared = [
        text[max(first, second) : min(first + len(mine), second + len(its))]
        for first in _places(mine, text) for second in _places(its, text)
    ]  # fmt: skip
    if not shared:  # copied with other marks between the words than the page has (`quoted_in`)
        return mine in its or its in mine
    return any(_backs(part, one.kind, one.value) for part in shared)


def _places(words: str, text: str) -> list[int]:
    return [found.start() for found in re.finditer(re.escape(words), text)]


_SaidBy = tuple[str, str, str, str]  # the attempt of a run, and its thing, statement and quote
SHOWN_AT_MOST = 500  # facts whose other wording a run was shown: those of turns long over go first
SEEN_AFTER = 0.5  # seconds: no model answers sooner, and calls sent together come within milliseconds


def _put[T](kept: dict[_SaidBy, T], by: _SaidBy, one: T) -> None:
    kept.pop(by, None)
    while len(kept) >= SHOWN_AT_MOST:
        del kept[next(iter(kept))]
    kept[by] = one


class KeptOf(NamedTuple):
    """What a person keeps to themselves of their own message (`Knowledge.kept_of`)."""

    key: str
    said: Said  # as it was said there
    now: str  # its statement as it stands
    hidden: bool  # they had it forgotten since


def _comes_back(gone: Said, read: Said, *, reading: bool) -> bool:
    """#1058: whether a fact taken from a record is one a person put out of the memory, in other words or in another
    language: the quote and the value stay as the paper has them. A reading has nobody to ask, so the quote alone is
    enough, but not where both have numbers that differ. In a person's own turn only the same number at the same place
    is: they may mean the other thing of that sentence."""
    its, theirs = (value if value and any(ch.isdigit() for ch in value) else None for value in (gone.value, read.value))
    repeat = gone.repeat or read.repeat
    alike = its is not None and theirs is not None and (
        _value_key(its, gone.kind) == _value_key(theirs, read.kind) or _same_day(its, theirs, repeat)
    )  # fmt: skip
    if not reading:
        return alike and gone.told_by(read, at_a_guess=False)
    if theirs is not None and not alike:
        told = _backs(gone.statement, read.kind, theirs) if its is None else _backs(read.statement, gone.kind, its)
        if not told:
            return False
    return gone.told_by(read, at_a_guess=True)


KEPT_AND_FORGOTTEN = "kept, forgotten"  # by who kept it, later: out of their own notes too
KEPT = "kept"  # a hide's detail in the privacy journal: kept from the others, not forgotten (#1039)
_BY_A_PERSON = (  # why a fact is hidden: the signed journal has every hide a person asked for, and no other
    "COALESCE((SELECT action FROM privacy_journal WHERE item = 'fact:' || fact.key ORDER BY seq DESC LIMIT 1), '') "
    "= 'hide'"
)
TELLING_DIGITS = 4  # a number this long is seldom another one by chance
Status = Literal["remembered", "updated", "same", "conflict", "older", "forgotten"]


@dataclass(frozen=True)
class Remembered:
    status: Status
    key: str
    version: int
    beside: str | None = None  # what the answer, or the reading, has of the same value and place (#1123)


def _iso_date(value: str | None) -> bool:
    try:
        return value is not None and len(value) == 10 and bool(date.fromisoformat(value))
    except ValueError:
        return False


def normalize(text: str) -> str:
    return " ".join(fold(text).casefold().split())


def _numbers(text: str) -> set[str]:
    return {run.lstrip("0") or "0" for run in _DIGITS.findall(text)}


def _written(number: re.Match[str]) -> str:
    """One number, however its digits are grouped: its cents kept apart, and left out when they are zeros."""
    if number["plain"] or number["code"]:
        return "".join(_DIGITS.findall(number[0]))
    whole = "".join(_DIGITS.findall(number["whole"] or number["units"]))
    cents = number["cents"] or number["part"] or ""
    return f"{whole}.{cents}" if cents.strip("0") else whole


def sum_of(value: str) -> str | None:
    """The one number of an amount, however its digits are grouped; none when it has no number, several, or a zero."""
    found = list(_NUMBER.finditer(value))
    number = _bare(_written(found[0])) if len(found) == 1 else "0"
    return number if number.strip("0.") else None


def _bare(number: str) -> str:
    return number.lstrip("0") or "0"


def numbers_held(text: str, quote: str, more: Collection[str] = ()) -> bool:
    """Every number of the text is in the quote, or among `more`: by its groups of digits as they stand, or as the same
    number grouped another way ("1.234,56" and 1234.56, #624). Never two numbers made one, nor a decimal point lost."""
    runs = _numbers(quote).union(more)
    whole = {_bare(_written(number)) for number in _NUMBER.finditer(quote)}
    return all(_numbers(number[0]) <= runs or _bare(_written(number)) in whole for number in _NUMBER.finditer(text))


def _value_key(value: str | None, kind: str | None) -> str:
    """A field's value for "is it the same": one number however its digits are grouped (#624). A value with more than
    one number, a date and an address stand as they are written."""
    text = value or ""
    found = list(_NUMBER.finditer(text))
    if len(found) != 1 or (kind or "").partition(":")[0] in ("date", "address"):
        return normalize(text)
    one = found[0]
    if one["code"]:  # an IBAN keeps its letters
        return normalize(text[: one.start()] + one[0].replace(" ", "") + text[one.end() :])
    return normalize(text[: one.start()] + _written(one) + text[one.end() :])


def quoted_in(quote: str, text: str) -> bool:
    """The quote is in the text word for word: as it stands, or by its words and numbers in their order, whatever
    the marks between them, a word broken at a line's end made whole (#624)."""
    if not normalize(quote):
        return False
    if normalize(quote) in normalize(text):
        return True
    wanted = _pieces(quote)
    return bool(wanted) and any(wanted in _pieces(form) for form in (text, _BROKEN.sub("", text)))


def _pieces(text: str) -> str:
    """The words and the numbers of a text in their order; what stands between two numbers is kept, so 1,5 is not 15
    and "12, 34" not "12 34"."""
    text = " ".join(fold(text).replace("\u00ad", "").casefold().split())
    found: list[str] = []
    last: re.Match[str] | None = None
    for piece in _PIECES.finditer(text):
        if last is not None and last[0][-1].isdigit() and piece[0][-1].isdigit():
            found.append(text[last.end() : piece.start()])
        found.append(piece[0])
        last = piece
    return "\n" + "\n".join(found) + "\n" if found else ""


def _date_numbers(value: str | None) -> set[str]:
    """A date's numbers as a statement may write them (7 for 07): its value's own digits, without leading zeros."""
    return set() if value is None else _numbers(value)


def _month_words(parts: Sequence[re.Match[str]], text: str) -> dict[int, int]:
    """The month words among a quote's parts, by their place. One that reads as another word there counts only with a
    number right by it, but for "th", "of" and "the" ("the 15th of may", never "you may pay")."""
    words, found = month_words(), {}
    for at, part in enumerate(parts):
        number = words.get(part[0].lower())
        if number is None:
            continue
        if _other_word(parts, at):
            before, after = at - 1, at + 1
            while before > 0 and (parts[before][0].lower() in _PARTICLES or _ending(parts, before, text)):
                before -= 1
            while after < len(parts) and parts[after][0].lower() in _PARTICLES:
                after += 1
            if not ((before >= 0 and parts[before][0].isdigit()) or (after < len(parts) and parts[after][0].isdigit())):
                continue
        found[at] = number
    return found


def _other_word(parts: Sequence[re.Match[str]], at: int) -> bool:
    """A month's word that is likely a verb or a name where it stands: "may" in small letters with nothing before it
    that goes with a month; the names Marta and Maja, which Serbian writes small as months; "Jan" before a surname."""
    word = parts[at][0]
    if word == "may":
        return at == 0 or parts[at - 1][0].lower() not in _BEFORE_MONTH
    if word == "Jan":
        return at + 1 < len(parts) and parts[at + 1][0].istitle()
    return word in ("Marta", "Maja")


def _ending(parts: Sequence[re.Match[str]], at: int, text: str) -> bool:
    """An ending written with the number before it is no word of its own ("15th", "15-go")."""
    before = parts[at - 1] if at > 0 else None
    return (
        before is not None
        and before[0].isdigit()
        and not parts[at][0].isdigit()
        and text[before.end() : parts[at].start()] in ("", "-")
    )


def _months_of(quote: str, day: int) -> tuple[set[int], set[int]]:
    """#472: the months the quote writes beside this day (a month's word at most `_BESIDE` words from it, or a number
    right by it, "15.03"), and every month it names in words. A comma parts a day and its month only next to the
    month's word ("March, 15", never "April bill, 15")."""
    text, parts = quote, list(_PARTS.finditer(quote))
    named = _month_words(parts, text)
    beside: set[int] = set()
    for at, part in enumerate(parts):
        if not part[0].isdigit() or int(part[0]) != day:
            continue
        for step in (-1, 1):
            crossed, parted, last, index = 0, False, at, at + step
            while 0 <= index < len(parts) and crossed <= _BESIDE and not parted:
                near, far = sorted((last, index))
                gap, word = text[parts[near].end() : parts[far].start()], parts[index][0]
                if index in named:
                    beside.add(named[index])
                    break
                if last == at and word.isdigit() and 1 <= int(word) <= 12 and gap.strip(" ") in ("", ".", "/", "-"):
                    beside.add(int(word))
                parted = any(mark in gap for mark in ",;:!?\n")
                crossed += 0 if step > 0 and _ending(parts, index, text) else 1
                last, index = index, index + step
    return beside, set(named.values())


def _backs(quote: str, kind: str | None, value: str) -> bool:
    """The quote holds the value: each of its numbers (a date's day and year), or the words of a value without any."""
    base = None if kind is None else kind.partition(":")[0]  # a named field ("date:expiry") is checked as its kind
    date = _ISO_DATE.fullmatch(value.strip()) if base == "date" else None
    if date is not None:
        year, month, day = (part.lstrip("0") for part in date.groups())
        held = _numbers(quote)
        if not {year, day} <= held:
            return False
        # the month beside the day must be the value's (#472); with none there, any month in numbers (the final
        # review's M1), and one in a word Core does not know is not checked
        months = {number for number in held - {year, day} if 1 <= int(number) <= 12}
        beside, _ = _months_of(quote, int(day))
        if beside:
            return month in {str(number) for number in beside}
        return not months or month in months or (month == day and day in held)
    if base == "date" and value.strip().startswith("--") and date_parts(value.strip()) is None:
        return False  # no day of a month or a year: "---45"
    if base == "date" and (monthly := _MONTHLY.fullmatch(value.strip())) is not None:
        return monthly.group(1).lstrip("0") in _numbers(quote)
    if base == "date" and (yearless := _YEARLESS.fullmatch(value.strip())) is not None:
        month, day = (int(part) for part in yearless.groups())
        held = _numbers(quote)
        if str(day) not in held:
            return False
        written = {int(number) for number in held - {str(day)} if 1 <= int(number) <= 12}
        if month == day and quote.count(str(day)) > 1:  # "11.11."
            written.add(day)
        beside, named = _months_of(quote, day)
        return month in (beside or written | named)  # "the 5th, 15th and 25th of March"
    if _numbers(value):
        return numbers_held(value, quote)
    return normalize(value) in normalize(quote)


def _repeat_of(kind: str | None, value: str | None, repeat: str | None) -> str | None:
    """#429: a date that comes back. A day of the year ("--03-15") is yearly and a day of the month ("---05") monthly,
    said or not; a full date repeats only when asked."""
    parts = None if value is None or (kind or "").partition(":")[0] != "date" else date_parts(value.strip())
    implied = None if parts is None or parts[0] is not None else ("yearly" if parts[1] is not None else "monthly")
    if repeat is None:
        return implied
    if repeat not in REPEATS or parts is None or implied not in (None, repeat):
        raise Refused("repeat: yearly or monthly, on a date")
    return repeat


def _same_day(one: str, other: str, repeat: str | None) -> bool:
    """Two values of a repeating date that name the same day: a yearless one and a full one, by month and day for a
    yearly repeat, by the day for a monthly one."""
    first, second = date_parts(one.strip()), date_parts(other.strip())
    if repeat is None or first is None or second is None or (first[0] is None) == (second[0] is None):
        return False
    if repeat == "yearly":
        return first[1:] == second[1:]
    return first[2] == second[2]


def _day_kept(one: str, other: str, repeat: str | None) -> bool:
    """A repeating date whose day did not move: the same month and day (yearly) or day (monthly), whatever the years
    say (the re-review's N1: this month's invoice of a bill due on the 5th). The last day of a short month keeps no
    day: 28 February is the 28th's or the 31st's, and the next month's invoice tells which (#469)."""
    first, second = date_parts(one.strip()), date_parts(other.strip())
    if repeat is None or first is None or second is None:
        return False
    if ends_short_month(one) and not ends_short_month(other):
        return False
    return first[1:] == second[1:] if repeat == "yearly" else first[2] == second[2]


class Things(NamedTuple):
    """The things a name means. A fact is written of the first, and replaces a value on any of `meant`; what was said
    before is looked for on `every`, and what was forgotten on `anybody`."""

    meant: Sequence[str] = ()  # one of each space, its own before the family's (#1135)
    every: Sequence[str] = ()  # also a second one of a space, as chance or two scripts made it
    anybody: Sequence[str] = ()  # also the member of that short name, though somebody is filed under it


def things_called(
    conn: sqlite3.Connection, name: str, kind: str, space: str, field_kind: str | None = None, member: str | None = None
) -> Things:
    """The things of this name that this space may mean: its own before the family's (#1135), and of several in one
    space the one that has this field, then the one written so (#1058). In the other script a thing of another kind is
    none: the cat is not the member of its name. "other" says no kind, so there it is that of the thing written so; and
    a thing of the kind comes before one that is only written so. `member`: whose short name it is, for a reading;
    they are meant only when nothing else is called so, and only as a person."""
    wanted, found, by_short_name = normalize(name), [], []
    for row in conn.execute(
        "SELECT id, space_id, type, name, aliases, EXISTS (SELECT 1 FROM fact WHERE entity_id = entity.id "
        "AND space_id = ? AND field_kind = ? AND superseded_by IS NULL AND status != 'hidden') AS has FROM entity "
        "WHERE status = 'active' AND space_id IN (?, 'shared')",
        (space, field_kind, space),
    ):
        names = _names(row)
        written = any(normalize(one) == wanted for one in names)
        place = (row["space_id"] == "shared", not row["has"], not written, str(row["id"]), str(row["type"]))
        if written or (_alike(kind, row["type"]) and any(same_across(name, one) for one in names)):
            found.append(place)
        elif member and row["type"] == "person" and any(same_name(member, one) for one in names):
            by_short_name.append(place)
    found, by_short_name = sorted(found), sorted(by_short_name)
    meant: dict[bool, str] = {}
    if kind == "other":
        kind = next((place[4] for place in found if not place[2] and place[4] != "other"), kind)
    of_its_kind = [place for place in found if _alike(kind, place[4])]
    for place in of_its_kind or found or by_short_name:
        meant.setdefault(place[0], place[3])
    every, anybody = ([place[3] for place in places] for places in (found or by_short_name, found + by_short_name))
    return Things([*meant.values()], every, anybody)


def same_name(one: str, other: str) -> bool:
    """#1058: whether two names are of one thing: written the same, or the same in the other script."""
    return normalize(one) == normalize(other) or same_across(one, other)


def _alike(one: str, other: str) -> bool:
    """Whether things of these two kinds may be one."""
    return one == other or "other" in (one, other)


def _names(thing: sqlite3.Row) -> list[str]:
    return [str(thing["name"]), *json.loads(thing["aliases"] or "[]")]


def _one_thing(one: sqlite3.Row, other: sqlite3.Row) -> bool:
    """Whether these two are one thing filed twice: in two spaces by any name of theirs, in one space by the main one
    alone, for two things of one space that share an other name are two things."""
    names = [_names(each) if one["space_id"] != other["space_id"] else [str(each["name"])] for each in (one, other)]
    alike = _alike(one["type"], other["type"])
    return alike and any(same_name(first, second) for first in names[0] for second in names[1])


def newer_value(conn: sqlite3.Connection, fact: sqlite3.Row) -> sqlite3.Row | None:
    """The current value of the field of a hidden fact, when there is another one by now: of its own thing, or of the
    same thing in the other space or the other script."""

    def thing(ident: str) -> sqlite3.Row:
        row: sqlite3.Row = conn.execute("SELECT * FROM entity WHERE id = ?", (ident,)).fetchone()
        return row

    row: sqlite3.Row
    for row in conn.execute(
        "SELECT * FROM fact WHERE entity_id IS NOT NULL AND field_kind = ? AND space_id = ? AND key != ? "
        "AND superseded_by IS NULL AND status != 'hidden' AND conflict_with IS NULL ORDER BY id",
        (fact["field_kind"], fact["space_id"], fact["key"]),
    ).fetchall():
        if row["entity_id"] == fact["entity_id"]:
            return row
        other = thing(row["entity_id"])
        if (
            fact["entity_id"] is not None
            and other["status"] == "active"
            and _one_thing(thing(fact["entity_id"]), other)
        ):
            return row
    return None


class Knowledge:
    def __init__(
        self,
        conn: sqlite3.Connection,
        events: EventLog,
        *,
        clock: Callable[[], float] = time.time,
        zone: tzinfo = UTC,
    ) -> None:
        self.conn = conn
        self.journal: PrivacyJournal | None = None  # set by the app: a person's hides go into the privacy journal
        self.forgetting: Forgetting | None = None  # #627: what the members' notes say of a forgotten thing
        self.events = events
        # #1123: by the attempt of a run and what it said, the other's fact that it was shown, and when
        self._shown: dict[_SaidBy, tuple[str, float]] = {}
        self._joined: dict[_SaidBy, str] = {}  # and what became of the two once it said so again
        self.ticks: Callable[[], float] = time.monotonic
        self.members: Sequence[str] = ()  # the names the family's members have in Klepa (#1058)
        # by that name, the surnames Telegram gave for them: a paper calls them by their full name
        self.surnames: Callable[[], Mapping[str, Collection[str]]] = dict
        self.clock = clock
        self.zone = zone  # the family's: `since` is a date there (the final review's M8)
        # stage 4b part 2: (old key, old version, new key, new version, new date) of a deadline that moved
        self.date_changed: Callable[[str, int, str, int, str], object] | None = None

    # ---- facts ------------------------------------------------------------------------------------------------------
    def remember(
        self,
        *,
        person: str,
        space: str,
        statement: str,
        source: Source,
        quote: str,
        entity: str | None = None,
        entity_type: str = "other",
        field_kind: str | None = None,
        field_value: str | None = None,
        external: bool,
        run_id: str | None = None,
        call_id: str | None = None,
        repeat: str | None = None,
        by_core: bool = False,
        reading: bool = False,
        asked: bool = False,
        first: Callable[[], object] | None = None,
        attempt: str | None = None,
    ) -> Remembered:
        """`by_core`: it goes to one person's space though they did not ask for that (#1034). `first`: what is written
        with the fact or not at all (#1032)."""
        self._check_quote(quote, source)
        repeat = _repeat_of(field_kind, field_value, repeat)
        if field_kind is not None and not (field_value or "").strip():
            raise Refused("a field needs its value: give value too, or no field")  # the final review's I5
        if field_value is not None and not _backs(quote, field_kind, field_value):
            as_written = "" if field_kind and field_kind.startswith("date") else ", or give it as they write it"
            raise Refused(f"the value is not in the quote: quote the words that hold it{as_written}")
        if not numbers_held(statement, quote, _numbers(field_value or "") | _date_numbers(field_value)):
            raise Refused(  # the final review's I3
                "the statement holds a number the quote does not: quote the words with it, or leave it out"
            )
        status = "extracted" if isinstance(source, RecordSource) else "confirmed"  # moved: as the person said it
        as_said = Said(statement, quote, field_kind, field_value, repeat)  # a year it gains below is not of this place

        def told(result: Status, key: str, version: int) -> Remembered:
            """#1104: who asks to keep it is written down with this source, whatever was known of it before."""
            if space != "shared" and not by_core and not isinstance(source, MigratedSource):
                self._keep(person, key, as_said, source)
            return Remembered(result, key, version)

        with transaction(self.conn):
            if first is not None:
                first()
            things = Things() if entity is None else self._things(entity, entity_type, space, field_kind, reading)
            entity_id = things.meant[0] if things.meant else None
            if isinstance(source, RecordSource):
                hidden = self._forgotten(source.evidence_id, things.anybody, field_kind, field_value, space, statement)
                if hidden is not None:  # the person said forget: reading the record again brings nothing back
                    return told("forgotten", str(hidden["key"]), int(hidden["version"]))
            same = self._same_statement(things.every, field_kind, space, statement)
            if same is not None:  # the final review's I4: a fact without a field, known already
                if status == "confirmed" and same["of_a_voice"]:  # #1032: said by themselves, it outlives the recording
                    version = int(same["version"]) + 1
                    row = self._insert_fact(
                        same["key"], version, space, entity_id, statement, None, field_value, source, quote, status,
                        None, external, person, run_id, call_id, repeat, by_core,
                    )  # fmt: skip
                    self.conn.execute("UPDATE fact SET superseded_by = ? WHERE id = ?", (row, same["id"]))
                    return told("same", str(same["key"]), version)
                version = self._kept_again(str(same["key"]), space, source, quote, person, run_id, call_id, asked)
                return told("same", str(same["key"]), version)
            current = None
            if entity_id is not None and field_kind is not None:
                current = self.conn.execute(
                    # in the same space only: a private word never replaces what the family shares (stage 3a)
                    "SELECT * FROM fact WHERE entity_id IN (SELECT value FROM json_each(?)) AND field_kind = ? "
                    "AND space_id = ? AND superseded_by IS NULL AND status != 'hidden' AND conflict_with IS NULL "
                    "ORDER BY id DESC LIMIT 1",
                    (json.dumps(things.meant), field_kind, space),
                ).fetchone()
            twin, by = None, (attempt or "", str(entity or ""), statement, quote)
            if entity_id is not None and isinstance(source, RecordSource) and as_said.value is not None:
                if (one := self.current([space], self._joined.get(by, ""))) is not None:  # #1123: and yet again
                    return told("same", str(one["key"]), int(one["version"]))
                twin = self._same_of_the_page(source, space, as_said, str(entity or ""), current, reading)
            equal = current is not None and (
                _value_key(current["field_value"], field_kind) == _value_key(field_value, field_kind)
                or _same_day(str(current["field_value"] or ""), str(field_value or ""), repeat or current["repeat"])
            )
            if current is not None and repeat is None:
                repeat = current["repeat"]  # a repeat stays with its fact
            if current is not None and equal:
                kept, said = (
                    date_parts(str(current["field_value"] or "").strip()),
                    date_parts((field_value or "").strip()),
                )
                if kept is not None and said is not None and kept[0] is not None and said[0] is None:
                    field_value = current["field_value"]  # a yearless value never replaces a full one (#429)
                gains_year = (  # the final review's I1: the year comes as a new version, but never a record's over a
                    kept is not None  # person's word
                    and said is not None
                    and kept[0] is None
                    and said[0] is not None
                    and not (status == "extracted" and current["status"] == "confirmed")
                )
                if not gains_year and not (status == "confirmed" and current["status"] == "extracted"):
                    if repeat is not None and current["repeat"] is None:
                        self.conn.execute("UPDATE fact SET repeat = ? WHERE id = ?", (repeat, current["id"]))
                    version = self._kept_again(
                        str(current["key"]), space, source, quote, person, run_id, call_id, asked
                    )
                    if twin is not None and self._said_once_more(by, twin):
                        key, version = self._join(str(current["key"]), str(twin["key"]), reading)
                        _put(self._joined, by, key)
                        return told("same", key, version)
                    return self._show(told("same", str(current["key"]), version), twin, by)
            if current is not None and status == "extracted" and current["status"] == "confirmed":
                known = self.conn.execute(  # the final review's I6: the same conflict once
                    "SELECT key, version, field_value FROM fact WHERE conflict_with = ? AND superseded_by IS NULL "
                    "AND status != 'hidden'",
                    (current["id"],),
                ).fetchall()
                for row in known:
                    if _value_key(row["field_value"], field_kind) == _value_key(field_value, field_kind):
                        return told("same", str(row["key"]), int(row["version"]))
            if isinstance(source, RecordSource) and not asked:  # who asks for just this has it, whatever was forgotten
                read = Said(statement, quote, field_kind, field_value, repeat)
                for gone in self._put_out(source.evidence_id, space):
                    was = Said(*gone[2:])
                    if _comes_back(was, read, reading=reading) or _one_of_a_place(was, read, source.text):
                        return told("forgotten", str(gone["key"]), int(gone["version"]))
            # rule 13: an older document never replaces a newer one's value (the final review's C2)
            if (
                current is not None
                and status == "extracted" == current["status"]
                and not equal  # the same day with its year: never older
                and self._older(source, current)
            ):
                return told("older", str(current["key"]), int(current["version"]))
            result: Status = "remembered"
            key, version, conflict = uuid.uuid4().hex[:16], 1, None
            if current is not None:
                if status == "extracted" and current["status"] == "confirmed":
                    conflict, result = int(current["id"]), "conflict"
                else:  # a person's word, also on the same value read before (I2), or a newer record
                    key, version, result = str(current["key"]), int(current["version"]) + 1, "updated"
                    by_core = by_core and bool(current["by_core"])  # what they asked to keep stays asked for
            row = self._insert_fact(
                key,
                version,
                space,
                entity_id,
                statement,
                field_kind,
                field_value,
                source,
                quote,
                status,
                conflict,
                external,
                person,
                run_id,
                call_id,
                repeat,
                by_core,
            )
            if result == "updated":
                assert current is not None
                self.conn.execute("UPDATE fact SET superseded_by = ? WHERE id = ?", (row, current["id"]))
                # the person's new word settles the conflicts beside the old one too (the final review's I6)
                self.conn.execute(
                    "UPDATE fact SET superseded_by = ? WHERE conflict_with = ? AND superseded_by IS NULL",
                    (row, current["id"]),
                )
            self.events.log("memory_fact", {"key": key, "version": version, "status": result})
            done = told(result, key, version)
            if result != "conflict":
                done = self._show(done, twin, by)
        if (  # stage 4b part 2: a reminder bound to this deadline asks its creator, once this is committed
            self.date_changed is not None
            and current is not None
            and result in ("updated", "conflict")
            and (field_kind or "").startswith("date")
            and _value_key(current["field_value"], field_kind) != _value_key(field_value, field_kind)
            and not equal  # the same day, now with its year: nothing moved (the final review's M3)
            and not _day_kept(str(current["field_value"] or ""), str(field_value or ""), repeat)
            and (moved := self._shown_date(str(field_value or ""), repeat)) is not None
        ):
            self.date_changed(str(current["key"]), int(current["version"]), key, version, moved)
        return done

    def _same_of_the_page(
        self, source: RecordSource, space: str, said: Said, about: str, current: sqlite3.Row | None, reading: bool
    ) -> sqlite3.Row | None:
        """#1123: a paper sent into the chat is remembered from by the answer and by its reading, each calling the thing
        and the field its own way. What the other of the two has from the same place of the page: the same value of the
        same kind, where the two quotes meet, and the very same quote for a small number, for that comes twice in a
        sentence. Of several, the one in the nearest words. Two facts of one reading, or of one answer, are two; so are
        those of two members. A person's own word is never one with a paper's, and one held back is shown to nobody."""
        if current is not None and current["status"] != "extracted":
            return None
        found = []
        for row in self.conn.execute(
            "SELECT f.*, e.name AS about, EXISTS (SELECT 1 FROM extraction_fact n JOIN extraction x "
            "ON x.id = n.extraction_id WHERE n.fact_key = f.key AND x.evidence_id = f.source_evidence_id) AS was_read "
            "FROM fact f JOIN entity e ON e.id = f.entity_id WHERE f.source_kind = 'record' "
            "AND f.source_evidence_id = ? AND f.source_page = ? AND f.space_id = ? AND f.superseded_by IS NULL "
            "AND f.status = 'extracted' AND f.conflict_with IS NULL AND f.field_kind IS NOT NULL AND f.id IS NOT ? "
            "AND NOT EXISTS (SELECT 1 FROM fact c WHERE c.conflict_with = f.id AND c.superseded_by IS NULL) "
            "AND NOT EXISTS (SELECT 1 FROM keeping k WHERE k.fact_key = f.key AND k.until IS NOT NULL) ORDER BY f.id",
            (source.evidence_id, source.page, space, None if current is None else current["id"]),
        ).fetchall():
            its = Said(row["statement"], row["quote"], row["field_kind"], row["field_value"], row["repeat"])
            whose = {self.member_called(name) for name in (about, str(row["about"]))} - {None}
            if bool(row["was_read"]) != reading and len(whose) < 2 and _one_of_a_place(said, its, source.text):
                found.append(row)
        away = held.back(self.conn, self.clock()) if found else {}
        found = [row for row in found if row["key"] not in away]
        near = SequenceMatcher(b=" ".join(sounds(said.statement)), autojunk=False)

        def nearness(row: sqlite3.Row) -> float:
            near.set_seq1(" ".join(sounds(str(row["statement"]))))
            return near.ratio()

        return max(found, key=nearness, default=None)

    def _show(self, done: Remembered, twin: sqlite3.Row | None, by: _SaidBy) -> Remembered:
        """Both are stored, and who came second sees the other's words: whether one date means two things is not in the
        words Core can compare."""
        if twin is None or not by[0]:
            return done
        _put(self._shown, by, (str(twin["key"]), self.ticks()))
        return replace(done, beside=str(twin["statement"]))

    def _said_once_more(self, by: _SaidBy, twin: sqlite3.Row) -> bool:
        """The same attempt says the same again after it was shown this one: they are one. Not when both calls came at
        once: then the model had seen nothing."""
        key, at = self._shown.get(by, ("", 0.0))
        return key == twin["key"] and self.ticks() - at >= SEEN_AFTER

    def joined_by(self, attempt: str) -> int:
        """How many times this attempt said a fact once more: that is no new one."""
        return sum(by[0] == attempt for by in self._joined)

    def _join(self, mine: str, its: str, reading: bool) -> tuple[str, int]:
        """The two facts are one from here, in the caller's transaction, and what hung on either hangs on it: the one
        that the family had before this paper, else the reading's, for it names things as the family knows them."""
        one, other = (
            self.conn.execute("SELECT * FROM fact WHERE key = ? AND superseded_by IS NULL", (key,)).fetchone()
            for key in ((mine, its) if reading else (its, mine))
        )
        if other["version"] > one["version"]:
            one, other = other, one
        key, version = str(one["key"]), int(one["version"])
        self.conn.execute("UPDATE fact SET superseded_by = ? WHERE id = ?", (one["id"], other["id"]))
        self.conn.execute(
            "UPDATE item SET fact_key = ?, fact_version = ? WHERE fact_key = ?", (key, version, other["key"])
        )
        # the answer's too: no new text of the paper takes it away (`retire_extracted`)
        self.conn.execute("UPDATE extraction_fact SET created = 0 WHERE fact_key = ?", (key,))
        keeping.joined(self.conn, str(other["key"]), key)
        keeping.journalled(self.conn, self.journal)
        self.events.log("memory_joined", {"key": other["key"], "into": key})
        return key, version

    def key_now(self, key: str) -> str:
        """The key this fact has now: one that was joined to another (#1123) is that other."""
        row = self.conn.execute(
            "SELECT into_.key FROM fact f JOIN fact into_ ON into_.id = f.superseded_by WHERE f.key = ? "
            "AND into_.key != f.key AND f.conflict_with IS NULL",
            (key,),
        ).fetchone()
        return key if row is None else self.key_now(str(row[0]))

    def _kept_again(
        self,
        key: str,
        space: str,
        source: Source,
        quote: str,
        person: str,
        run_id: str | None,
        call_id: str | None,
        asked: bool,
    ) -> int:
        """Who says themselves what they have from a paper makes it their own word: a version that says the same, which
        no new reading of the paper takes away. Where else they say it, `keeping_said` knows (#1104). The version that
        holds now."""
        now = self.conn.execute("SELECT * FROM fact WHERE key = ? AND superseded_by IS NULL", (key,)).fetchone()
        version = int(now["version"])
        if not asked or space == "shared" or not isinstance(source, MessageSource) or now["source_kind"] != "record":
            return version
        row = self._insert_fact(
            key, version + 1, space, now["entity_id"], now["statement"], now["field_kind"], now["field_value"], source,
            quote, "confirmed", now["conflict_with"], False, person, run_id, call_id,
            now["repeat"],
        )  # fmt: skip
        self.conn.execute("UPDATE fact SET superseded_by = ? WHERE id = ?", (row, now["id"]))
        self.conn.execute(  # what a paper says against it stands beside the row that holds
            "UPDATE fact SET conflict_with = ? WHERE conflict_with = ? AND superseded_by IS NULL", (row, now["id"])
        )
        return version + 1

    def _keep(self, person: str, key: str, said: Said, source: RecordSource | MessageSource) -> None:
        words, now = (said.statement, said.quote, said.kind, said.value, said.repeat), self.clock()
        kept = keeping.keep(self.conn, person, key, now)
        if isinstance(source, RecordSource):
            keeping.said(self.conn, kept, words, now, record=source.evidence_id, page=source.page)
        else:
            keeping.said(self.conn, kept, words, now, chat=source.chat_id, message=source.message_id)
        keeping.journalled(self.conn, self.journal)

    def came_back(self, facts: Collection[tuple[str, int]]) -> None:
        """#1032: these facts have the value of before again: what hangs on their day goes back with them."""
        for key, version in facts:
            row = self.conn.execute(
                "SELECT field_kind, field_value, repeat FROM fact WHERE key = ? AND version = ?", (key, version)
            ).fetchone()
            day = self._shown_date(str(row["field_value"] or ""), row["repeat"])
            if self.date_changed is not None and str(row["field_kind"] or "").startswith("date") and day is not None:
                self.date_changed(key, version - 1, key, version, day)

    def _shown_date(self, value: str, repeat: str | None) -> str | None:
        """The date a moved deadline asks about: a one-off's own; a repeat's next one after today (#429)."""
        if repeat is None:
            return value if _iso_date(value) else None
        today = datetime.fromtimestamp(self.clock(), self.zone).date()
        found = next_date(value, repeat, today)
        return None if found is None else found.isoformat()

    def _older(self, source: Source, current: sqlite3.Row) -> bool:
        """The incoming record was received before the record the current value came from."""
        if not isinstance(source, RecordSource) or current["source_kind"] != "record":
            return False
        dates = self.conn.execute(
            "SELECT (SELECT received_at FROM evidence WHERE id = ?), (SELECT received_at FROM evidence WHERE id = ?)",
            (source.evidence_id, current["source_evidence_id"]),
        ).fetchone()
        return dates[0] is not None and dates[1] is not None and str(dates[0]) < str(dates[1])

    def _forgotten(
        self,
        record: str,
        things: Sequence[str],
        field_kind: str | None,
        field_value: str | None,
        space: str,
        statement: str,
    ) -> sqlite3.Row | None:
        """A fact the person hid that this record already gave: the same field and value, or the same statement. One
        that only a later reading had no more of is not among them."""
        for row in self.conn.execute(
            "SELECT key, version, entity_id, field_kind, field_value, statement FROM fact WHERE key IN (SELECT key "
            "FROM fact WHERE source_kind = 'record' AND source_evidence_id = ? UNION SELECT k.fact_key "
            "FROM keeping_said s JOIN keeping k ON k.id = s.keeping_id WHERE s.evidence_id = ?) AND space_id = ? "
            "AND (source_kind = 'record' OR space_id != 'shared') AND status = 'hidden' AND superseded_by IS NULL "
            f"AND ({_BY_A_PERSON} OR NOT EXISTS (SELECT 1 FROM extraction_fact n WHERE n.fact_key = fact.key "
            "AND n.created = 1))",
            (record, record, space),
        ):
            same_field = (
                field_kind is not None
                and row["field_kind"] == field_kind
                and row["entity_id"] in things
                and _value_key(row["field_value"], field_kind) == _value_key(field_value, field_kind)
            )
            if same_field or normalize(row["statement"]) == normalize(statement):
                found: sqlite3.Row = row
                return found
        return None

    def asked_to_keep(self, person: str, key: str) -> None:
        """#1034: this person asks for what Core may have kept for them by itself before."""
        with transaction(self.conn):
            self.conn.execute("UPDATE fact SET by_core = 0 WHERE key = ? AND space_id = ?", (key, f"personal:{person}"))

    def secrets(self, person: str) -> list[Said]:
        """What this person asked to keep to themselves, as it stands now. Not what Core kept by itself, nor what a
        paper of theirs says: there are many of those, and one word of them is in nearly every sentence (#1034)."""
        rows = self.conn.execute(
            "SELECT statement, quote, field_kind, field_value, repeat FROM fact WHERE space_id = ? "
            "AND superseded_by IS NULL AND status != 'hidden' AND by_core = 0",
            (f"personal:{person}",),
        ).fetchall()
        return [Said(*row) for row in rows]

    def kept_since(self, person: str, since: float) -> list[sqlite3.Row]:
        """What this person asked to keep of their own messages since then, a present too (#1073); by each message that
        says what holds now, for the last may name less of it (#1090)."""
        rows = self.conn.execute(
            "SELECT s.statement, s.quote, s.chat_id AS source_chat_id, s.message_id AS source_message_id, "
            "s.at AS created_at, s.field_value, s.field_kind, now.statement AS says_now, now.field_value AS value_now "
            f"{keeping.FROM} AND k.forgotten_at IS NULL "
            "JOIN fact now ON now.key = k.fact_key AND now.superseded_by IS NULL AND now.status != 'hidden' "
            "WHERE k.person_id = ? AND s.message_id IS NOT NULL AND s.at >= ? "
            "ORDER BY s.at, s.rowid",
            (person, since),
        ).fetchall()

        def holds_now(row: sqlite3.Row) -> bool:
            if row["statement"] == row["says_now"]:
                return True
            said, now = (_value_key(row[name], row["field_kind"]) for name in ("field_value", "value_now"))
            return said == now != ""

        return [row for row in rows if holds_now(row)]

    def birthdays(self) -> list[sqlite3.Row]:
        """The birthdays the family's memory has, and of whom (#1073)."""
        rows = self.conn.execute(
            "SELECT f.statement, f.field_kind, f.field_value, f.source_chat_id, e.name AS about FROM fact f "
            "LEFT JOIN entity e ON e.id = f.entity_id WHERE f.space_id = 'shared' AND f.superseded_by IS NULL "
            "AND f.status != 'hidden' AND f.repeat = 'yearly' AND f.field_kind LIKE 'date%'"
        ).fetchall()
        births = tuple(birth_words())
        return [
            row for row in rows
            if any(normalize(word).startswith(births)
                   for word in re.findall(r"\w+", f"{row['field_kind']} {row['statement']}"))
        ]  # fmt: skip

    def _put_out(self, record: str, space: str) -> list[sqlite3.Row]:
        """What a person forgot of this record, or keeps from the others."""
        found = self.conn.execute(
            "SELECT fact.key, now.version, fact.statement, fact.quote, fact.field_kind, fact.field_value, fact.repeat "
            "FROM fact JOIN fact now ON now.key = fact.key AND now.superseded_by IS NULL AND now.status = 'hidden' "
            "WHERE fact.source_kind = 'record' AND fact.source_evidence_id = ? AND fact.space_id = ? "
            f"AND (fact.superseded_by IS NULL OR fact.space_id != 'shared') AND {_BY_A_PERSON} ORDER BY fact.id",
            (record, space),
        ).fetchall()
        return (
            found
            + self.conn.execute(  # of theirs also what they first kept from another place (#1104)
                f"SELECT k.fact_key AS key, now.version, {keeping.WORDS} {keeping.FROM} AND k.forgotten_at IS NOT NULL "
                "JOIN fact now ON now.key = k.fact_key AND now.superseded_by IS NULL AND now.status = 'hidden' "
                "WHERE s.evidence_id = ? AND 'personal:' || k.person_id = ? ORDER BY k.id, s.rowid",
                (record, space),
            ).fetchall()
        )

    def put_out_of(self, record: str, space: str) -> list[tuple[str, Said]]:
        """The same, each by its key, as `said_of` gives what is still held (#1101)."""
        return [(str(row["key"]), Said(*row[2:])) for row in self._put_out(record, space)]

    def was_put_out(self, record: str, chat: int, message: int, said: Said, about: str | None) -> str | None:
        """The fact the family's memory was to forget of a person's own voice message, when this is the same: the
        reading took it from the record, their turns from the message it is (#1032, #1058)."""
        for row in self.conn.execute(
            "SELECT f.statement, f.quote, f.field_kind, f.field_value, f.repeat, f.key, e.name, e.aliases "
            "FROM (SELECT * FROM fact WHERE space_id = 'shared' AND status = 'hidden' AND superseded_by IS NULL "
            "AND ((source_kind = 'record' AND source_evidence_id = ?) "
            f"OR (source_kind = 'message' AND source_chat_id = ? AND source_message_id = ?)) AND {_BY_A_PERSON}) f "
            "LEFT JOIN entity e ON e.id = f.entity_id ORDER BY f.id",
            (record, chat, message),
        ).fetchall():
            gone = Said(*row[:5])
            names = [str(name) for name in (row["name"] or "", *json.loads(row["aliases"] or "[]"))]
            same_value = gone.kind is not None and gone.kind == said.kind and (
                any(same_name(about or "", name) for name in names)
                and _value_key(gone.value, gone.kind) == _value_key(said.value, said.kind)
            )  # fmt: skip
            same = same_value or normalize(gone.statement) == normalize(said.statement)
            if same or _comes_back(gone, said, reading=False):
                return str(row["key"])
        return None

    def kept_of(
        self, person: str, records: Collection[str], chat: int | None = None, message: int | None = None
    ) -> list[KeptOf]:
        """What this person asked to keep to themselves of their own message, taken from it or from its recording, and
        what of theirs they had forgotten since; also as it was before they corrected it (#1032, #1089)."""
        rows = keeping.of(self.conn, person, records, None if chat is None or message is None else (chat, message))
        now = {str(row["key"]): self.said(str(row["key"])) for row in rows}
        return [
            KeptOf(str(row["key"]), Said(*row[2:]), now[row["key"]][0].statement, bool(row["hidden"]))
            for row in rows if now[row["key"]]
        ]  # fmt: skip

    def kept_by(self, person: str) -> list[KeptOf]:
        """All that this person keeps from the others, forgotten too, each as it stands."""
        rows = self.conn.execute(
            "SELECT f.key, k.forgotten_at IS NOT NULL, f.statement, f.quote, f.field_kind, f.field_value, f.repeat "
            "FROM keeping k JOIN fact f ON f.key = k.fact_key AND f.superseded_by IS NULL "
            "WHERE k.person_id = ? AND k.until IS NULL ORDER BY k.id",
            (person,),
        ).fetchall()
        return [KeptOf(str(row[0]), Said(*row[2:]), str(row["statement"]), bool(row[1])) for row in rows]

    def open_kept(self, person: str, keys: Collection[str]) -> None:
        with transaction(self.conn):
            keeping.opened(self.conn, person, keys, self.clock())
            keeping.journalled(self.conn, self.journal)

    def said_of(self, record: str, space: str) -> list[tuple[str, Said]]:
        """What this space holds from the record now, each by its key (#739); of one person's also as the record had it
        before they said it themselves (#1090)."""
        rows = self.conn.execute(
            "SELECT fact.key, fact.statement, fact.quote, fact.field_kind, fact.field_value, fact.repeat FROM fact "
            "JOIN fact now ON now.key = fact.key AND now.space_id = fact.space_id AND now.superseded_by IS NULL "
            "WHERE fact.source_kind = 'record' AND fact.source_evidence_id = ? AND fact.space_id = ? "
            "AND now.status != 'hidden' AND (fact.superseded_by IS NULL OR fact.space_id != 'shared') ORDER BY fact.id",
            (record, space),
        ).fetchall()
        found = [(str(row[0]), Said(*row[1:])) for row in rows]
        if space != "shared":
            kept = keeping.of(self.conn, space.partition(":")[2], [record])
            found += [(str(row["key"]), Said(*row[2:])) for row in kept if not row["hidden"]]
        return list(dict.fromkeys(found))

    def may_come_back(self, key: str) -> bool:
        """Whether an undo brings this fact of the family's back: not when its recording is one person's (`_hide`)."""
        row = self.conn.execute("SELECT * FROM fact WHERE key = ? AND superseded_by IS NULL", (key,)).fetchone()
        return not self._of_a_private_record(row)

    def _of_a_private_record(self, fact: sqlite3.Row) -> bool:
        row = self.conn.execute("SELECT space_id FROM evidence WHERE id = ?", (fact["source_evidence_id"],)).fetchone()
        return row is not None and row["space_id"] != "shared"

    def _same_statement(
        self, things: Sequence[str], field_kind: str | None, space: str, statement: str
    ) -> sqlite3.Row | None:
        if field_kind is not None:
            return None
        wanted = normalize(statement)
        for row in self.conn.execute(
            "SELECT id, key, version, statement, status = 'extracted' AND EXISTS (SELECT 1 FROM evidence e "
            "WHERE e.id = source_evidence_id AND e.kind = 'voice') AS of_a_voice FROM fact WHERE field_kind IS NULL "
            "AND space_id = ? AND superseded_by IS NULL AND status != 'hidden' "
            "AND (entity_id IN (SELECT value FROM json_each(?)) OR (entity_id IS NULL AND ?))",
            (space, json.dumps(things), not things),
        ):
            if normalize(row["statement"]) == wanted:
                found: sqlite3.Row = row
                return found
        return None

    def known_to_all(self, statement: str, about: str | None, kind: str | None, value: str | None) -> list[sqlite3.Row]:
        """#1009: what the whole family may have already of this: the same words, or the same field and value of the
        same thing."""
        found = []
        wanted = normalize(statement)
        for row in self.conn.execute(
            "SELECT f.*, e.name AS about, e.aliases FROM fact f LEFT JOIN entity e ON e.id = f.entity_id "
            "WHERE f.space_id = 'shared' AND f.superseded_by IS NULL AND f.status != 'hidden' "
            "AND f.conflict_with IS NULL ORDER BY f.id"
        ):
            names = [] if row["about"] is None else [str(row["about"]), *json.loads(row["aliases"] or "[]")]
            same = about is not None and kind is not None and kind == row["field_kind"]
            same = same and any(same_name(str(about), one) for one in names)
            same = same and _value_key(value, kind) == _value_key(row["field_value"], kind)
            if same or (normalize(row["statement"]) == wanted and value in (None, row["field_value"])):
                found.append(row)
        return found

    def said(self, key: str) -> list[Said]:
        """The fact as it stands."""
        rows = self.conn.execute(
            "SELECT statement, quote, field_kind, field_value, repeat FROM fact WHERE key = ? "
            "AND superseded_by IS NULL",
            (key,),
        ).fetchall()
        return [Said(*row) for row in rows]

    def _insert_fact(
        self,
        key: str,
        version: int,
        space: str,
        entity_id: str | None,
        statement: str,
        field_kind: str | None,
        field_value: str | None,
        source: Source,
        quote: str,
        status: str,
        conflict: int | None,
        external: bool,
        person: str,
        run_id: str | None,
        call_id: str | None,
        repeat: str | None = None,
        by_core: bool = False,
    ) -> int:
        record = source if isinstance(source, RecordSource) else None
        message = source if isinstance(source, MessageSource) else None
        moved = source.name if isinstance(source, MigratedSource) else None
        cursor = self.conn.execute(
            "INSERT INTO fact(key, version, space_id, entity_id, statement, field_kind, field_value, source_kind, "
            "source_evidence_id, source_page, source_chat_id, source_message_id, quote, status, conflict_with, "
            "derived_under_external, created_by, run_id, call_id, created_at, migrated_from, repeat, by_core) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                key,
                version,
                space,
                entity_id,
                statement,
                field_kind,
                field_value,
                "record" if record is not None else "message",
                None if record is None else record.evidence_id,
                None if record is None else record.page,
                0 if moved is not None else None if message is None else message.chat_id,
                0 if moved is not None else None if message is None else message.message_id,
                quote,
                status,
                conflict,
                int(external),
                person,
                run_id,
                call_id,
                self.clock(),
                moved,
                repeat,
                int(by_core),
            ),
        )
        return int(cursor.lastrowid or 0)

    @staticmethod
    def _check_quote(quote: str, source: Source) -> None:
        if len(quote) > QUOTE_MAX:
            raise Refused(f"the quote is longer than {QUOTE_MAX} characters")
        if not quoted_in(quote, source.text):
            raise Refused("the quote is not in the source: copy one unbroken stretch of it, word for word")

    # ---- entities ---------------------------------------------------------------------------------------------------
    def entity_id(self, name: str, type: str, space: str) -> str:
        with transaction(self.conn):
            return self._things(name, type, space).meant[0]

    def member_called(self, name: str) -> str | None:
        """The member of this name, as Klepa has them; None when it is nobody's, or could be two of them."""
        return member_of(name, tuple(self.members), self._surnames())

    def _surnames(self) -> Surnames:
        return tuple((one, tuple(theirs)) for one, theirs in self.surnames().items())

    def called_on(self, page: str, name: str) -> str | None:
        """How the page calls the member of this name."""
        return written_as(page, name, tuple(self.members), self._surnames())

    def _things(self, name: str, type: str, space: str, field_kind: str | None = None, reading: bool = False) -> Things:
        """The things of this name, or a new one. By a short name, or the full one with a surname, a member is found
        only by a reading, which calls people as the paper does, and only as a person: a plumber has one too."""
        kind = type if type in ENTITY_TYPES else "other"
        member = self.member_called(name) if reading and kind == "person" else None
        things = things_called(self.conn, name, kind, space, field_kind, member)
        if things.meant:
            return things
        if kind in ("person", "other"):  # a member of the household has one name here
            name = member or next((one for one in self.members if same_name(name, one)), name)
        entity_id = f"{kind}:{uuid.uuid4().hex[:12]}"
        now = self.clock()
        self.conn.execute(
            "INSERT INTO entity(id, space_id, type, name, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            (entity_id, space, kind, name.strip(), now, now),
        )
        return Things([entity_id], [entity_id], [entity_id])

    # ---- reading ----------------------------------------------------------------------------------------------------
    def recall(
        self, spaces: Sequence[str], *, about: str | None = None, person: str | None = None, limit: int = 30,
        viewer: str | None = None,
    ) -> list[dict[str, Any]]:  # fmt: skip
        """`viewer`: who reads it in their own chat; nobody else is shown their words (`_words`)."""
        rows = self._current(spaces)
        if about is not None:
            stems = [normalize(word) for word in _WORD.findall(about)]
            rows = [row for row in rows if self._matches(row, stems)]
        items = [self._fact_item(row, viewer) for row in rows[:limit]]
        if person is not None:
            items += [self._habit_item(row, viewer) for row in self.habits(person)]
        return [item | {"since": self._date(item["since"])} for item in items]

    def _date(self, at: float) -> str:
        return datetime.fromtimestamp(at, self.zone).date().isoformat()

    def facts_matching(
        self, spaces: Sequence[str], stems: Sequence[str], limit: int, *, viewer: str | None = None
    ) -> list[dict[str, Any]]:
        wanted = [normalize(stem) for stem in stems if stem.strip()]
        if not wanted:
            return []
        rows = [row for row in self._current(spaces) if self._matches(row, wanted, prefix=True)]
        found = [self._fact_item(row, viewer) for row in rows]
        return [item | {"since": self._date(item["since"])} for item in found[:limit]]

    def _current(self, spaces: Sequence[str]) -> list[sqlite3.Row]:
        """What these spaces' reader is told, but what is held back for somebody else (#1039)."""
        marks = ", ".join("?" * len(spaces))
        return self.conn.execute(
            "SELECT f.*, e.name AS entity_name, e.aliases AS entity_aliases, c.key AS conflict_key, "
            "r.space_id AS record_space FROM fact f LEFT JOIN evidence r ON r.id = f.source_evidence_id "
            "LEFT JOIN entity e ON e.id = f.entity_id LEFT JOIN fact c ON c.id = f.conflict_with "
            f"WHERE f.superseded_by IS NULL AND f.status != 'hidden' AND f.space_id IN ({marks}) "
            "AND f.key NOT IN (SELECT value FROM json_each(?)) ORDER BY f.created_at DESC, f.id DESC",
            (*spaces, held.hidden_from(self.conn, self.clock(), spaces)),
        ).fetchall()

    @staticmethod
    def _matches(row: sqlite3.Row, stems: Sequence[str], *, prefix: bool = False) -> bool:
        names = [row["entity_name"] or "", *json.loads(row["entity_aliases"] or "[]")]
        words = _WORD.findall(normalize(" ".join([row["statement"], row["field_value"] or "", *names])))
        # either script finds the other, written with or without the marks (item 53.5 of #53; the final review's I1)
        words += [plain(word) for word in words]
        forms = [{form for form in (stem, plain(stem)) if form} for stem in stems]  # an empty form matches nothing
        if prefix:
            return any(word.startswith(form) for each in forms for form in each for word in words)
        text = " ".join(words)
        return bool(forms) and all(each and any(form in text for form in each) for each in forms)

    @staticmethod
    def _words(quote: str, may_read: bool) -> dict[str, str]:
        """#1028: the one way a quote is shown: whole, or not at all. One sentence may hold a thing for the family and
        one for its speaker, and a part of it may say what the whole does not ("Otto pays - no, Felix")."""
        return {"quote": quote} if may_read else {}

    def _told_by_quote(self, row: sqlite3.Row, viewer: str | None) -> bool:
        """#1039: whether the words this fact of a family record stands on hold what somebody else keeps to themselves
        from that record. The record itself is the family's to open; the memory does not say it."""
        if row["space_id"] != "shared":
            return False
        its = Said("", row["quote"])
        if keeping.wordless(self.conn, [str(row["source_evidence_id"])], but=viewer):  # #1120: what it was is lost
            return True
        own = keeping.by_others(self.conn, viewer, str(row["source_evidence_id"]))
        return any(Said(*one).told_by(its, at_a_guess=False) for one in own)

    def _fact_item(self, row: sqlite3.Row, viewer: str | None) -> dict[str, Any]:
        source: dict[str, Any]
        if row["migrated_from"] is not None:
            source = {"migrated": row["migrated_from"]}
        elif row["source_kind"] == "record":
            source = {"record": row["source_evidence_id"], "page": row["source_page"]}
        else:
            source = {"chat": row["source_chat_id"], "message": row["source_message_id"]}
        conflict = None if row["conflict_key"] is None else f"fact:{row['conflict_key']}"
        if row["source_kind"] == "record":  # who may open the record may read of it
            may_read = (row["record_space"] == "shared" and not self._told_by_quote(row, viewer)) or (
                viewer is not None and row["record_space"] == f"personal:{viewer}"
            )
        else:
            may_read = viewer is not None and viewer == row["created_by"]
        return {
            "kind": "fact",
            "id": f"fact:{row['key']}",
            "statement": row["statement"],
            "about": row["entity_name"],
            "source": source,
            **self._words(row["quote"], may_read),
            "status": row["status"],
            "since": row["created_at"],
            "conflict": conflict,
        }

    def _habit_item(self, row: sqlite3.Row, viewer: str | None) -> dict[str, Any]:
        return {
            "kind": "habit",
            "id": f"habit:{row['id']}",
            "value": row["value"],
            "about": row["kind"],
            "source": {"migrated": row["migrated_from"]}
            if row["migrated_from"] is not None
            else {"chat": row["source_chat_id"], "message": row["source_message_id"]},
            **self._words(row["quote"], viewer == row["person_id"]),
            "status": row["status"],
            "since": row["created_at"],
            "conflict": None,
        }

    # ---- forgetting -------------------------------------------------------------------------------------------------
    def forget(self, spaces: Sequence[str], person: str, item: str) -> None:
        self._set_hidden(spaces, person, item, hidden=True)

    def restore(self, spaces: Sequence[str], person: str, item: str, *, own: Collection[str] = ()) -> None:
        """`own`: the person's own copies of it, by their keys, which go when the family has it again (#1039)."""
        with transaction(self.conn):
            self._hide(spaces, person, item, hidden=False)
            self._drop_own(person, own)

    def drop_own(self, person: str, own: Collection[str]) -> None:
        with transaction(self.conn):
            self._drop_own(person, own)

    def _drop_own(self, person: str, own: Collection[str]) -> None:
        keeping.opened(self.conn, person, own, self.clock())
        keeping.journalled(self.conn, self.journal)
        for key in own:
            self.conn.execute(
                "UPDATE fact SET status = 'hidden' WHERE key = ? AND space_id = ? AND superseded_by IS NULL",
                (key, f"personal:{person}"),
            )
            self.events.log("memory_hidden", {"item": f"fact:{key}", "reason": "shared"})

    def keep_from_others(self, person: str, keys: Collection[str]) -> None:
        """#1039: these facts of the family's leave its memory, for this person keeps what they tell to themselves. The
        notes and the talk of that person alone keep it."""
        with transaction(self.conn):
            for key in keys:
                self._hide(["shared"], person, f"fact:{key}", hidden=True, detail=KEPT)

    def keep_instead(self, person: str, keys: Collection[str]) -> None:
        """These facts were forgotten just now by who keeps them to themselves: their own notes and talk have them
        again, and they alone may put them back."""
        with transaction(self.conn):
            for key in keys:
                with contextlib.suppress(Refused):  # another value is current by now: it stays forgotten
                    self._hide(["shared"], person, f"fact:{key}", hidden=False)
                    self._hide(["shared"], person, f"fact:{key}", hidden=True, detail=KEPT)

    def keeper(self, item: str) -> str | None:
        """Who keeps from the others what this fact tells, when that is why it is hidden."""
        row = self.conn.execute(
            "SELECT action, detail, person_id FROM privacy_journal WHERE item = ? ORDER BY seq DESC LIMIT 1", (item,)
        ).fetchone()
        kept = row is not None and row["action"] == "hide" and row["detail"] in (KEPT, KEPT_AND_FORGOTTEN)
        return str(row["person_id"]) if kept else None

    def shared_in(self, run_id: str, *, besides: str) -> int:
        """How many facts of people's messages a turn has shared, but for one that says the same as this."""
        rows = self.conn.execute(
            "SELECT statement FROM fact WHERE run_id = ? AND space_id = 'shared' AND source_kind = 'message'", (run_id,)
        ).fetchall()
        return sum(normalize(row["statement"]) != normalize(besides) for row in rows)

    def drop_own_copies(self, person: str, key: str) -> None:
        """#802: the person asked that this fact is for everyone, so the same one they had for themself is hidden: two
        would drift apart. The same is one of the same words, or one from the same message with the same field and value
        of the same thing: another message may have said more. One an item stands on stays."""
        with transaction(self.conn):
            shared = self.current(["shared"], key)
            if shared is None:
                return
            own = self.conn.execute(
                "SELECT f.*, e.name AS about FROM fact f LEFT JOIN entity e ON e.id = f.entity_id "
                "WHERE f.space_id = ? AND f.source_kind = 'message' AND f.superseded_by IS NULL "
                "AND f.status != 'hidden' AND NOT EXISTS (SELECT 1 FROM item i WHERE i.fact_key = f.key)",
                (f"personal:{person}",),
            ).fetchall()
            about = self.conn.execute("SELECT name FROM entity WHERE id = ?", (shared["entity_id"],)).fetchone()
            for row in own:
                same_field = (
                    row["field_kind"] is not None
                    and self.conn.execute(  # any of the messages they said it in (#1090)
                        "SELECT 1 FROM keeping k JOIN keeping_said s ON s.keeping_id = k.id WHERE k.fact_key = ? "
                        "AND s.chat_id = ? AND s.message_id = ?",
                        (row["key"], shared["source_chat_id"], shared["source_message_id"]),
                    ).fetchone()
                    and row["field_kind"] == shared["field_kind"]
                    and _value_key(row["field_value"], row["field_kind"])
                    == _value_key(shared["field_value"], shared["field_kind"])
                    and about is not None
                    and row["about"] is not None
                    and normalize(row["about"]) == normalize(about["name"])
                )
                if same_field or normalize(row["statement"]) == normalize(shared["statement"]):
                    self.conn.execute("UPDATE fact SET status = 'hidden' WHERE id = ?", (row["id"],))
                    keeping.opened(self.conn, person, [str(row["key"])], self.clock())
                    keeping.journalled(self.conn, self.journal)
                    self.events.log("memory_hidden", {"item": f"fact:{row['key']}", "reason": "shared"})

    def retire_extracted(self, record: str, keep: Collection[str], extraction_id: int) -> int:
        """Stage 3b: a new extraction of the record's text is done; the facts an earlier extraction of it remembered
        and this one did not are hidden, in the caller's transaction. A fact a person confirmed, and one a person's own
        turn took from the record, are never touched. How many were hidden."""
        rows = self.conn.execute(
            "SELECT DISTINCT f.key FROM fact f JOIN extraction_fact n ON n.fact_key = f.key "
            "JOIN extraction x ON x.id = n.extraction_id "
            "WHERE x.evidence_id = ? AND x.id < ? AND n.created = 1 AND f.source_kind = 'record' "
            "AND f.source_evidence_id = ? "
            "AND f.status = 'extracted' AND f.superseded_by IS NULL",
            (record, extraction_id, record),
        ).fetchall()
        hidden = 0
        for row in rows:
            if row["key"] in keep:
                continue
            self.conn.execute(
                "UPDATE fact SET status = 'hidden' WHERE key = ? AND superseded_by IS NULL AND status = 'extracted'",
                (row["key"],),
            )
            self.events.log("memory_hidden", {"item": f"fact:{row['key']}", "reason": "new_text"})
            hidden += 1
        return hidden

    def _set_hidden(self, spaces: Sequence[str], person: str, item: str, *, hidden: bool) -> None:
        with transaction(self.conn):
            self._hide(spaces, person, item, hidden=hidden)

    def fact(self, spaces: Sequence[str], key: str) -> sqlite3.Row | None:
        """The fact's current version in these spaces, unless hidden (stage 4b: a reminder for a deadline)."""
        row = self.current(spaces, key)
        return None if row is None or row["status"] == "hidden" else row

    def current(self, spaces: Sequence[str], key: str) -> sqlite3.Row | None:
        marks = ", ".join("?" * len(spaces))
        row: sqlite3.Row | None = self.conn.execute(
            f"SELECT * FROM fact WHERE key = ? AND superseded_by IS NULL AND space_id IN ({marks})",
            (self.key_now(key), *spaces),
        ).fetchone()
        return row

    def newer(self, row: sqlite3.Row) -> sqlite3.Row | None:
        return newer_value(self.conn, row)

    def _hide(self, spaces: Sequence[str], person: str, item: str, *, hidden: bool, detail: str | None = None) -> None:
        kind, _, ident = item.partition(":")
        if kind == "fact":
            ident = self.key_now(ident)
            item = f"fact:{ident}"
        if (keeper := self.keeper(item)) is not None and keeper != person:  # not theirs to know of, nor to bring back
            raise Refused("no such fact")
        if hidden and keeper is not None and detail is None:
            detail = KEPT_AND_FORGOTTEN  # it stays theirs alone to bring back
        if kind == "fact":
            row = self.current(spaces, ident)
            if row is None:
                raise Refused("no such fact")
            field = row["field_kind"] is not None and row["conflict_with"] is None
            if not hidden and field and self.newer(row) is not None:  # the final review's M6: never two current values
                raise Refused("another value is current now")
            if (
                not hidden and row["space_id"] == "shared" and self._of_a_private_record(row)
            ):  # #1032: its recording is one person's
                raise Refused("no such fact")
            restored = "confirmed" if row["source_kind"] == "message" else "extracted"
            self.conn.execute("UPDATE fact SET status = ? WHERE id = ?", ("hidden" if hidden else restored, row["id"]))
            space = str(row["space_id"])
            if hidden:
                keeping.forgotten(self.conn, ident, self.clock())
            else:
                keeping.back(self.conn, ident)
            source = row["source_evidence_id"] if row["source_kind"] == "record" else None
            if source is None and space != "shared":  # the paper it was read from, before they said it too (#1090)
                paper = self.conn.execute(
                    "SELECT source_evidence_id, created_at FROM fact WHERE key = ? AND source_kind = 'record' "
                    "UNION ALL SELECT s.evidence_id, s.at FROM keeping_said s JOIN keeping k ON k.id = s.keeping_id "
                    "WHERE k.fact_key = ? AND s.evidence_id IS NOT NULL ORDER BY 2 DESC LIMIT 1",
                    (ident, ident),
                ).fetchone()
                source = None if paper is None else paper[0]
        elif kind == "habit" and ident.isdigit():
            found = self.conn.execute("SELECT kind FROM habit WHERE id = ?", (int(ident),)).fetchone()
            changed = self.conn.execute(
                "UPDATE habit SET status = ? WHERE id = ? AND person_id = ? AND superseded_by IS NULL",
                ("hidden" if hidden else "active", int(ident), person),
            ).rowcount
            if changed != 1:
                raise Refused("no such habit of this person")
            space, source = f"personal:{person}", None
            detail = str(found["kind"])  # a newer version of the habit keeps its kind (#161)
        else:
            raise Refused("name a fact or a habit by its id")
        if self.journal is not None:  # the signed privacy journal (stage 4c part 4A): a restore re-applies it
            self.journal.record("hide" if hidden else "unhide", item, space, person, source, detail=detail)
            keeping.journalled(self.conn, self.journal)
        if self.forgetting is not None:  # #627: out of the notes too, or back into them
            if hidden:
                self.forgetting.open(item, person, space, but=person if detail == KEPT else None)
            else:
                self.forgetting.undo(item)
        self.events.log("memory_hidden" if hidden else "memory_restored", {"item": item})

    # ---- habits -----------------------------------------------------------------------------------------------------
    def learn_habit(
        self, *, person: str, kind: str, value: str, quote: str, source: MessageSource | MigratedSource
    ) -> int:
        if kind not in HABIT_KINDS:
            raise Refused("a habit is about language, length, format, naming or tone")
        if len(value) > HABIT_MAX:
            raise Refused(f"a habit is at most {HABIT_MAX} characters")
        if not _plain(value):  # the final review's C1: a habit lands in the system prompt
            raise Refused("a habit is one plain line of words")
        self._check_quote(quote, source)
        if not _backs(quote, None, value):
            raise Refused("the value is not in the quote")
        with transaction(self.conn):
            cursor = self.conn.execute(
                "INSERT INTO habit(person_id, kind, value, quote, source_chat_id, source_message_id, created_at, "
                "migrated_from) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    person,
                    kind,
                    value.strip(),
                    quote,
                    *(
                        (0, 0, self.clock(), source.name)
                        if isinstance(source, MigratedSource)
                        else (source.chat_id, source.message_id, self.clock(), None)
                    ),
                ),
            )
            habit = int(cursor.lastrowid or 0)
            self.conn.execute(
                "UPDATE habit SET superseded_by = ? WHERE person_id = ? AND kind = ? AND id != ? "
                "AND superseded_by IS NULL",
                (habit, person, kind, habit),
            )
            self.events.log("memory_habit", {"habit": habit, "kind": kind})
        return habit

    def habits(self, person: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM habit WHERE person_id = ? AND status = 'active' AND superseded_by IS NULL "
            "ORDER BY created_at DESC, id DESC",
            (person,),
        ).fetchall()

    # ---- disclosure -------------------------------------------------------------------------------------------------
    def disclose(self, *, person: str, run_id: str | None, tool: str, kind: str, item: str, space: str) -> None:
        self.conn.execute(
            "INSERT INTO disclosure_log(at, person_id, run_id, tool, kind, item, space_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (self.clock(), person, run_id, tool, kind, item, space),
        )

    def saw_own_personal(self, person: str, since: float) -> bool:
        return (
            self.conn.execute(
                # records and facts: a person's own habits are no personal record (the final review's I7)
                "SELECT 1 FROM disclosure_log l WHERE person_id = ? AND space_id = ? AND at >= ? AND kind != 'habit' "
                # nor is their own voice message (#1032): they said it, they were not given it
                "AND NOT EXISTS (SELECT 1 FROM evidence e WHERE l.kind = 'record' AND e.id = l.item "
                "AND e.kind = 'voice' AND e.authenticated_subject = l.person_id AND l.tool = 'served' "
                "AND COALESCE(e.tags, '') NOT LIKE '%forwarded%') "
                # and what a module read in the person's own account, a mailbox: only a query keeps its arguments
                "UNION ALL SELECT 1 FROM module_call WHERE person_id = ? AND bytes > 0 AND args IS NULL AND at >= ? "
                "LIMIT 1",
                (person, f"personal:{person}", since, person, since),
            ).fetchone()
            is not None
        )
