"""What may stand in a find (#638): no link, no number to call or to pay to, and no day, time or sum that was not in
what the look was shown. Each check gives the reason as the model reads it, or None.

A rule cannot see that a day stands beside the wrong thing. It sees one that stands nowhere.
"""

from __future__ import annotations

import functools
import re
from dataclasses import dataclass
from datetime import date, timedelta

from ..kept import names_day
from ..locale import day_glue, day_joins
from ..payments import written_numbers
from ..week_check import days_in, strange_times, strange_words, times_in, weekdays_in

MOST_CHARS = 500
_WORD = re.compile(r"\w+")
_HOUR = re.compile(r"(?<![\d.,:])([01]?\d|2[0-3])(?:[.h]([0-5]\d))?(?![.,:]?\d)")


@dataclass(frozen=True)
class Seen:
    """`text`: all that was shown; `loose`: the part of it that others wrote; `hints`: what the modules' own lines ask
    to be said, a source's name perhaps."""

    text: str
    loose: str
    today: date
    hints: tuple[str, ...] = ()

    @functools.cached_property
    def days(self) -> set[date]:
        return {self.today, *(day for _, _, day in days_in(self.text, self.today))}

    @functools.cached_property
    def weekdays(self) -> set[int]:
        return {day.weekday() for day in self.days} | {each for _, _, each in weekdays_in(self.text)}

    @functools.cached_property
    def times(self) -> set[str]:
        """Those written as such, and in what others wrote also "10.30" and a bare "10"."""
        return times_in(self.text) | {f"{int(hour):02d}:{minute or '00'}" for hour, minute in _HOUR.findall(self.loose)}

    def has(self, day: date) -> bool:
        return day in self.days or names_day(self.text, day)


def wrong(text: str, seen: Seen) -> str | None:
    """The first thing that keeps this text from going out."""
    if not text:
        return "text: say what it is"
    if len(text) > MOST_CHARS:
        return f"text: at most {MOST_CHARS} characters, it has {len(text)}"
    return next((why for check in (_links, _days, _times, _sums) if (why := check(text, seen)) is not None), None)


def rests(text: str, seen: Seen) -> bool:
    """Whether every day, time and sum of it is among what was shown."""
    return not any(check(text, seen) for check in (_days, _times, _sums))


def _links(text: str, seen: Seen) -> str | None:
    sums = {number for number, money in written_numbers(text).items() if money}
    for one in strange_words(text, seen.hints):
        if any(ch.isalpha() for ch in one) or not set(written_numbers(one)) & sums:
            return f"text: no link, address, phone or account number may stand in it: {one}"
    return None


def _days(text: str, seen: Seen) -> str | None:
    dates, named = days_in(text, seen.today), weekdays_in(text)
    for start, end, number in named:
        beside = [day for since, until, day in dates if _beside(text, end, since) or _beside(text, until, start)]
        if beside and number not in {day.weekday() for day in beside}:
            return f"text: {beside[0]} is a {beside[0]:%A}"
        if not beside and number not in seen.weekdays:
            return "text: a weekday that stands in nothing you were shown"
    ahead = {"tomorrow": 1, "after_tomorrow": 2}
    words = set(_WORD.findall(text.lower()))
    said = [day for _, _, day in dates]
    said += [seen.today + timedelta(days=step) for key, step in ahead.items() if words & day_joins()[key]]
    strange = next((day for day in said if not seen.has(day)), None)
    return None if strange is None else f"text: {strange} stands in nothing you were shown"


@functools.cache
def _between() -> re.Pattern[str]:
    glue = "|".join(sorted(map(re.escape, day_glue()), key=len, reverse=True))
    return re.compile(rf"[\s,.(]*(?:(?:{glue})\s+)?", re.IGNORECASE)


def _beside(text: str, end: int, start: int) -> bool:
    return 0 <= start - end <= 8 and _between().fullmatch(text, end, start) is not None


def _times(text: str, seen: Seen) -> str | None:
    strange = strange_times(text, seen.times)
    return f"text: a time that stands in nothing you were shown: {', '.join(strange)}" if strange else None


def _sums(text: str, seen: Seen) -> str | None:
    there = written_numbers(seen.text)
    strange = [number for number, money in written_numbers(text).items() if money and number not in there]
    return f"text: a sum that stands in nothing you were shown: {', '.join(strange)}" if strange else None
