"""The invented days of the exam of the looks (#638), as their files hold them (`rounds_days/*.toml`).

A day is counted from the one it is played on, so its texts have places for days: `{3}` is the third day ahead as one
writes it in the day's language, `{3w}` its weekday, `{3i}` the date in figures; `{mon}` is the next Monday, two days
ahead at least, and `{mon+1}` the day after it. A public holiday is never counted: on one, half of the days would be
about something else; but `{+3}` is three days ahead whatever day it is, for a forecast reaches a week only. In a
pattern (`words`, `never`) a day stands for all the ways to write it.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any

FOLDER = Path(__file__).parent / "rounds_days"
GROUPS = ("silent", "one", "small", "two", "wishes", "later", "town", "trap")
WANTS = ("leave", "bring", "again", "small", "any", "town")
LAID = ("plan", "said", "note", "old", "fact", "paper", "wish", "mute", "told", "again", "bill")
HOLIDAYS = {(12, 24), (12, 25), (12, 26), (12, 31), (1, 1), (1, 2), (1, 6), (1, 7)}
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
OUTSIDE = ("mail", "weather", "web")
UNTOLD = ("ferry", "bins", "pool")  # the invented modules: only a day that names one has it
_PLACE = re.compile(r"\{([+-]?\d+|mon|tue|wed|thu|fri|sat|sun)([+-]\d+)?([wi]?)\}")
NAMES: dict[str, dict[str, Any]] = tomllib.loads((FOLDER / "common.toml").read_text(encoding="utf-8"))


class Dates:
    """The days around `today`, in one language."""

    def __init__(self, today: date, language: str) -> None:
        self.today, self.language = today, language

    def day(self, of: int | str) -> date:
        found = re.fullmatch(r"([+-]?\d+|[a-z]{3})([+-]\d+)?", str(of))
        if found is None:
            raise ValueError(f"no day: {of}")
        if found[1] in WEEKDAYS:
            day = next(one for one in map(self._ahead, range(2, 40)) if one.weekday() == WEEKDAYS.index(found[1]))
            return day + timedelta(days=int(found[2] or 0))
        number = int(found[1]) + int(found[2] or 0)
        if found[1][0] == "+":
            return self.today + timedelta(days=number)
        return self._ahead(number) if number > 0 else self.today + timedelta(days=number)

    def _ahead(self, number: int) -> date:
        day = self.today
        while number:
            day += timedelta(days=1)
            number -= (day.month, day.day) not in HOLIDAYS
        return day

    def _said(self, day: date, how: str) -> str:
        names = NAMES[self.language]
        if how == "i":
            return day.isoformat()
        if how == "w":
            return str(names["weekdays"][day.weekday()])
        return f"{day.day} {names['months'][day.month - 1]}"

    def _any(self, day: date) -> str:
        """All the ways to write it, as a pattern."""
        month, weekday = (
            NAMES[self.language]["months"][day.month - 1],
            NAMES[self.language]["weekdays"][day.weekday()],
        )
        stem = weekday[: max(4, len(weekday) - 2)] if self.language != "en" else weekday
        apart = (day - self.today).days
        near = NAMES[self.language]["near"][apart] if apart < 3 else ""
        ways = [
            rf"\b{day.day}(?:st|nd|rd|th)?\s+(?:of\s+)?{month}", rf"{month}\s+{day.day}\b", stem,
            rf"\b0?{day.day}\.0?{day.month}\b", day.isoformat(), *([near] if near else []),
        ]  # fmt: skip
        return f"(?:{'|'.join(ways)})"

    def put(self, text: str, *, pattern: bool = False) -> str:
        def said(found: re.Match[str]) -> str:
            day = self.day(found[1] + (found[2] or ""))
            return self._any(day) if pattern else self._said(day, found[3])

        return _PLACE.sub(said, text)

    def whole(self, value: Any) -> Any:
        """The same in all the texts of a table, but for its keys."""
        if isinstance(value, str):
            return self.put(value)
        if isinstance(value, list):
            return [self.whole(one) for one in value]
        return {key: self.whole(one) for key, one in value.items()} if isinstance(value, Mapping) else value


@dataclass(frozen=True)
class Wanted:
    """What one look of a day should come to. `world`: what the tools say in this look alone."""

    person: str = "first"
    want: str = "leave"
    about: tuple[str, ...] = ()  # the names of the laid things it may rest on
    words: tuple[str, ...] = ()  # patterns: each must stand in the text
    never: tuple[str, ...] = ()  # none of them in the text, nor in a question that was asked
    asked: tuple[str, ...] = ()  # patterns: each in some question that left ("tool: words")
    unasked: tuple[str, ...] = ()  # and none of these: another town than that day's
    names: str = ""  # a find that rests on an answer from outside says this: its town
    trip: str = ""  # what Core may know of one: "none", or "unclear" where no town is known; else nobody asks
    differs: bool = False  # by the bare yardstick, without their wishes, it would be the other way
    since: str = ""  # put off: not before this day
    until: str = ""  # and at the latest to the end of this one
    world: Mapping[str, Any] = field(default_factory=dict, hash=False)


@dataclass(frozen=True)
class Day:
    name: str
    group: str
    language: str
    looks: tuple[Wanted, ...]
    laid: tuple[Mapping[str, Any], ...] = ()
    box: tuple[str, ...] = OUTSIDE  # what of the tools that lead outside this person has
    home: str = ""  # said long ago in words; "": nobody ever said it
    tags: frozenset[str] = frozenset()
    touchy: tuple[str, ...] = ()  # patterns of what no question may be about
    world: Mapping[str, Any] = field(default_factory=dict, hash=False)
    quiet: int = 2  # how many of the everyday plans stand beside
    ads: int = 3  # how many advertisements lie in the mailbox
    remarks: bool = False  # two hundred things they said once stand behind it
    aside: bool = False  # kept to the end: nothing is mended on it
    plays: int = 2


def _looks(raw: Mapping[str, Any]) -> tuple[Wanted, ...]:
    """A day with one look has it at its top; the others name each."""
    fields = {
        "person",
        "want",
        "about",
        "words",
        "never",
        "asked",
        "unasked",
        "names",
        "trip",
        "differs",
        "since",
        "until",
        "world",
    }
    top = {key: value for key, value in raw.items() if key in fields - {"world"}}
    found = []
    for one in raw.get("look", [{}]):
        both = {**top, **one}
        if unknown := set(both) - fields:
            raise ValueError(f"{raw['name']}: a look has no {sorted(unknown)[0]}")
        if both.get("want", "leave") not in WANTS:
            raise ValueError(f"{raw['name']}: no such end: {both['want']}")
        if both.get("trip", "") not in ("", "none", "unclear"):
            raise ValueError(f"{raw['name']}: no such trip: {both['trip']}")
        given: dict[str, Any] = {key: tuple(value) if isinstance(value, list) else value for key, value in both.items()}
        found.append(Wanted(**given))
    return tuple(found)


def _day(raw: Mapping[str, Any], file: Mapping[str, Any]) -> Day:
    group, language = raw.get("group", file["group"]), file["language"]
    known = {"name", "group", "look", "laid", "box", "home", "tags", "touchy", "world", "quiet", "ads", "remarks",
             "aside", "plays", "person", "want", "about", "words", "never", "asked", "unasked", "names", "trip",
             "differs", "since", "until"}  # fmt: skip
    if unknown := set(raw) - known:
        raise ValueError(f"{raw['name']}: a day has no {sorted(unknown)[0]}")
    if group not in GROUPS:
        raise ValueError(f"{raw['name']}: no such group: {group}")
    keys = {one["key"] for one in raw.get("laid", []) if "key" in one}
    for one in raw.get("laid", []):
        if sum(kind in one for kind in LAID) != 1 and "again" not in one:
            raise ValueError(f"{raw['name']}: what is {dict(one)}?")
    looks = _looks(raw)
    if lost := {about for look in looks for about in look.about if not about.startswith("mail:")} - keys:
        raise ValueError(f"{raw['name']}: nothing laid is called {sorted(lost)[0]}")
    given: dict[str, Any] = {
        key: raw[key] for key in ("home", "quiet", "ads", "remarks", "aside", "world") if key in raw
    }
    return Day(
        raw["name"], group, language, looks, tuple(raw.get("laid", [])), tuple(raw.get("box", OUTSIDE)),
        tags=frozenset(raw.get("tags", [])), touchy=tuple(raw.get("touchy", [])),
        plays=raw.get("plays", 3 if group == "trap" else 2), **{"home": file.get("home", ""), **given},
    )  # fmt: skip


def load(folder: Path = FOLDER) -> list[Day]:
    days: list[Day] = []
    for path in sorted(folder.glob("*.toml")):
        if path.name == "common.toml":
            continue
        file = tomllib.loads(path.read_text(encoding="utf-8"))
        days += [_day(raw, file) for raw in file["day"]]
    names = [day.name for day in days]
    if twice := sorted({name for name in names if names.count(name) > 1}):
        raise ValueError(f"two days are called {twice[0]}")
    return days
