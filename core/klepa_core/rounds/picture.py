"""The picture of now a round begins with (#638): made by Core without a model, of the family's own words and of fields.

A matter has a number in it, and Core knows what stands behind each. Nothing in it is a stranger's, and what somebody
keeps is there as "an event, kept" for that person alone.
"""

from __future__ import annotations

import re
import sqlite3
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from ..daynotes import DayNotes
from ..host.recent import one_line
from ..set_before import Unsaid
from ..week import Week
from .near import Near, hints, lately, near
from .old import OLD_DAYS, Remark
from .own import Own
from .places import Places
from .still import of_module, seen_now
from .store import FORGOTTEN

MOST_TOKENS = 2500
TOKEN_CHARS = 3
WORDS_CHARS = 300  # of one remark or wish
PRESSES = 20
_KEY = re.compile("\x00([^\x00]*)\x01")
_CAME = {
    "told": "told by you", "left": "looked at and left", "waiting": "to be looked at again",
    "reminder": "a reminder told it", "reminder_ask": "a question about a reminder", "week_summary": "a week's summary",
    "filed": "what a new paper gave", "pay": "a question about a payment", "catchup": "what older papers gave",
    "fact_moved": "a day that moved", "nudge": "the morning's bills", "kept_lost": "a word after a restore",
    "link_ended": "an account that must be linked again",
}  # fmt: skip


@dataclass(frozen=True)
class Picture:
    text: str
    numbers: dict[str, str]  # "3" -> "item:12", "o1" -> "fact:<key>", "n2" -> "note:<ref>"
    near: tuple[Near, ...]


@dataclass
class _Part:
    title: str
    rank: int  # what is cut first when it is too long: the highest
    lines: list[str] = field(default_factory=list)
    cut: int = 0

    def text(self) -> str:
        more = [f"({self.cut} more, not shown)"] if self.cut else []
        return "\n".join([f"## {self.title}", *([*self.lines, *more] or ["none"])])


def said_day(day: date) -> str:
    return f"{day:%A}, {day.day} {day:%B} {day.year}"


def _from_to(since: date, until: date) -> str:
    return said_day(since) if since == until else f"{said_day(since)} to {said_day(until)}"


def _mark(key: str, prefix: str = "") -> str:
    """The place of a matter's number, which it gets when the picture is cut to its length."""
    return f"\x00{prefix}|{key}\x01"


class Pictures:
    """`chats` and `names`: each member's Telegram id and what each is called. `town`: where the family lives, if it is
    known from the config."""

    def __init__(
        self,
        own: Own,
        days: DayNotes,
        week: Week,
        zone: ZoneInfo,
        *,
        town: str | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.own, self.days, self.week = own, days, week
        self.conn: sqlite3.Connection = own.conn
        self.chats: Mapping[str, int] = own.members
        self.names: Mapping[str, str] = own.names
        self.zone, self.clock = zone, clock
        self.places = Places(own, days, week, zone, town=town, clock=clock)

    def make(
        self, person: str, *, old: Sequence[tuple[Remark, str]] = (), news: Sequence[str] = (),
        first: Sequence[tuple[str, str]] = (), most: int = MOST_TOKENS,
    ) -> Picture:  # fmt: skip
        """`old`: the remarks that were picked, each with its plan's key; `news`: the modules' lines on what is new;
        `first`: the keys of what an earlier look left for this one, each with why."""
        now = datetime.fromtimestamp(self.clock(), self.zone)
        today = now.date()
        unsaid = self.own.unsaid(person)
        things = near(self.own, self.week, person, today, unsaid=unsaid)
        name = one_line(self.names[person], 40)
        where = self.places.where(person)
        lives = f" Home: {one_line(where.home, 40)}." if where.home else ""
        head = f"Now: {said_day(today)}, {now:%H:%M}. The person: {name}.{lives}"
        away = [f"- {one.town}: {_from_to(one.since, one.until)}" for one in where.away]
        away += [f"- not known where, so name no town: {_from_to(*days)}" for days in where.unclear]
        ahead = [f"- {one}: {why}" for key, why in first if (one := self._still(person, key, unsaid)) is not None]
        parts = [
            *([_Part("First of all", 0, ahead)] if ahead else []),
            *([_Part("Away from home", 0, away)] if away else []),
            _Part("Near (number, matter)", 0, [near_line(one, today) for one in things]),
            _Part("Hints", 1, [
                "- " + one.words.format(*(_mark(key) for key in one.keys))
                for one in hints(self.own, person, things, today)
            ]),
            _Part("New since the last look", 2, [f"- {line}" for line in news]),
            _Part("Old things that may fit", 4, [
                f"- {_mark(one.key, 'o')}, for {_mark(plan)}: {self._words(one.text)} "
                f"({self.names.get(one.by, 'somebody') if one.by else 'from a paper'}, {said_day(one.said_on)})"
                for one, plan in old
            ]),
            _Part("Their own words, last seven days", 5, self._notes(person, today)),
            _Part("Their wishes", 3, self._wishes(person, unsaid)),
            _Part("Looked at or told lately", 6, self._lately(person, {one.seen.key for one in things}, unsaid)),
        ]  # fmt: skip
        return _numbered(_cut(head, parts, most * TOKEN_CHARS), tuple(things))

    def today(self) -> date:
        return datetime.fromtimestamp(self.clock(), self.zone).date()

    def plans(self, person: str, shown: Sequence[str] = ()) -> Picture:
        """The plans alone, each as it stands in the picture: what the step that picks is shown of them. `shown`: the
        keys of a list that was shown before, which keep their numbers; what came since is left out."""
        today = self.today()
        things = tuple(one for one in near(self.own, self.week, person, today) if not shown or one.seen.key in shown)
        return _numbered("\n".join(near_line(one, today) for one in things), things, shown)

    @staticmethod
    def _words(text: str) -> str:
        return f'"{one_line(text, WORDS_CHARS)}"'

    def _notes(self, person: str, today: date) -> list[str]:
        """The sentences of their notes, the newest last; what they keep has no place here."""
        since = today - timedelta(days=OLD_DAYS)
        return [
            f"- {_mark(f'note:{one.ref}', 'n')} {said_day(one.day)}: {self._words(one.text)}"
            for one in self.days.standing(person)
            if one.day >= since and not self.own.kept(person, one.text)
        ]

    def _wishes(self, person: str, unsaid: Unsaid) -> list[str]:
        """What they asked to be told, what they want to hear no more of, and their last presses."""
        found = [
            f"- {_mark(f'wish:{row["id"]}', 'w')}, asked for: {self._words(row['words'])}"
            for row in self.conn.execute(
                "SELECT id, words FROM round_interest WHERE person_id = ? AND ended_at IS NULL ORDER BY id", (person,)
            )
        ]
        for row in self.conn.execute(
            "SELECT kind, value FROM taste WHERE person_id = ? AND undone_at IS NULL ORDER BY id", (person,)
        ):
            matter = self._still(person, str(row["value"]), unsaid) if row["kind"] == "matter" else None
            if row["kind"] == "sort":
                found.append(f"- not for them: {one_line(row['value'], 40)}")
            elif matter is not None:  # a sender's name is a stranger's word: Core holds that one by itself
                found.append(f"- not for them: anything about {matter}")
        for row in self.conn.execute(
            "SELECT * FROM (SELECT * FROM find WHERE person_id = ? AND pressed IS NOT NULL AND why IS NOT ? "
            "ORDER BY id DESC LIMIT ?) ORDER BY id",
            (person, FORGOTTEN, PRESSES),
        ):
            about = self._still(person, str(row["about"]), unsaid) or "an earlier matter"
            day = datetime.fromtimestamp(row["made_at"], self.zone).date()
            found.append(f"- {said_day(day)}: {row['pressed']}, {row['sort']}, about {about}")
        return found

    def _lately(self, person: str, there: set[str], unsaid: Unsaid) -> list[str]:
        found = []
        for one in lately(self.conn, person, self.chats[person], self.clock(), self.zone):
            came = _CAME.get(one.came, one.came)
            if one.key is None:
                found.append(f"- {said_day(one.day)}: {came}")
            elif one.key in there:
                found.append(f"- {_mark(one.key)}: {came}, {said_day(one.day)}")
            elif (matter := self._still(person, one.key, unsaid)) is not None:
                found.append(f"- {matter}: {came}, {said_day(one.day)}")
        return found

    def label(self, person: str, key: str) -> str | None:
        """What it is, without a number; None when they may not see it any more."""
        text = self._still(person, key, self.own.unsaid(person))
        return None if text is None else _KEY.sub("", text).strip()

    def _still(self, person: str, key: str, unsaid: Unsaid) -> str | None:
        """A matter by its number and what it is, when they may still see it."""
        if (its := of_module(key)) is not None:  # its own number, and no word of what it says
            return f"{its[1]} in {its[0]}"
        if key.startswith("paper:"):
            return f"{_mark(key, 'p')} a paper"
        if key.startswith("wish:"):
            return f"{_mark(key, 'w')} (a wish)"
        seen = seen_now(self.own, self.days, person, key, unsaid)
        prefix = "n" if key.startswith("note:") else ""
        return None if seen is None else f"{_mark(key, prefix)} {one_line(seen.text, WORDS_CHARS)}"


def with_numbers(text: str, number: Callable[[str], str]) -> str:
    """A line made here, with the numbers that somebody else gives."""
    return _KEY.sub(lambda found: number(found[1].partition("|")[2]), text)


def near_line(one: Near, today: date) -> str:
    text = f"{_mark(one.seen.key)}. {one_line(one.seen.text, WORDS_CHARS)}"
    hour = f", {one.hour}" if one.hour else ""
    if one.how == "open":
        text += ", to do, no day"
    elif one.how == "left":
        text += f", was due {said_day(one.day)}, not done"
    elif one.how == "often":
        at = f" at {', '.join(one.times)}" if one.times else ""
        until = f" until {said_day(one.until)}" if one.until else ""
        text += f", often{at}, next {said_day(one.day)}{until}"
    elif one.until is not None and one.until > one.day:
        text += f", {'since ' if one.day < today else ''}{said_day(one.day)}{hour} to {said_day(one.until)}"
    else:
        text += f", {'' if one.kind == 'event' else 'by '}{said_day(one.day)}{hour}"
    text += ", the day is only what the repeat gives" if one.guessed else ""
    return text + (f"; reminder {', '.join(one.reminders)}" if one.reminders else "")


def _cut(head: str, parts: Sequence[_Part], most: int) -> str:
    """The whole text; when it is too long, the last lines of the least important part go first."""

    def text() -> str:
        return "\n\n".join([head, *(part.text() for part in parts)])

    while len(whole := text()) > most:
        part = max((part for part in parts if part.lines), key=lambda part: part.rank, default=None)
        if part is None:
            break
        part.lines.pop()
        part.cut += 1
    return whole


def _numbered(text: str, things: tuple[Near, ...], shown: Sequence[str] = ()) -> Picture:
    """Each matter gets its number where it first stands, and is found by it after; those of `shown` have theirs."""
    given = {key: str(place) for place, key in enumerate(shown, start=1)}
    numbers = {place: key for key, place in given.items()}
    counts: dict[str, int] = {}

    def number(found: re.Match[str]) -> str:
        prefix, _, key = found[1].partition("|")
        if key not in given:
            counts[prefix] = counts.get(prefix, 0) + 1
            given[key] = f"{prefix}{counts[prefix]}"
            numbers[given[key]] = key
        return given[key]

    return Picture(_KEY.sub(number, text), numbers, things)
