"""#1209: what the text of a week's or month's summary must say, and what may not stand in it. Of texts alone, without
the database: `week.Week.write` asks, and says what to mend.

That a day is said proves that it stands in the text, not that it stands beside its thing: two days changed about pass.
"""

from __future__ import annotations

import functools
import itertools
import re
from collections.abc import Callable, Collection, Iterator, Sequence
from datetime import date, timedelta

from .knowledge import normalize
from .locale import common_words, day_glue, day_joins, little_words, month_words, weekday_numbers, weekday_words
from .rounds.own import bare, said_as

WEEK_CHARS, MONTH_CHARS, MUST_CHARS = 700, 1200, 80  # a summary's length, and for each thing past the fifth
FEW_MUSTS = 5
LONG_SPAN = 3  # days between the ends of a span that says no single day of it
LONG_DIGITS = 5  # a number to call or to pay to, not a year or a room
_DASH = "[-\u2010-\u2015]"
_WORD = re.compile(r"\w+")
_TIME = re.compile(
    r"(?<![\d:.])(\d{1,2}):([0-5]\d)(?!\d|:\d)(?:\s?([ap])\.?m\b)?|(?<![\d:.])(\d{1,2})\s?([ap])\.?m\b", re.I
)
_LINK = re.compile(  # each from where a word begins, so that a long run of letters and dots is read once
    r"https?://\S+|(?<![\w.+-])[\w.+-]+@[\w.-]+|(?<![\w.@-])[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}\b(?:/\S*)?",
    re.I | re.A,
)
_NO_NUMBER = re.compile(  # days, years and hours, which are no numbers to call
    r"\d{4}-\d\d-\d\d|(?<![\d.])\d{1,2}\.\d{1,2}(?:\.(?:\d{4}|\d\d))?(?![\d.]?\d)|(?<!\d)\d{1,2}:\d\d(?!\d)|"
    r"(?<!\d)(?:19|20)\d\d(?!\d)"
)
_NUMBER = re.compile(r"\d(?:[ \u00a0\u202f/().-]{0,2}\d)*")


def most_chars(month: bool, musts: int) -> int:
    return (MONTH_CHARS if month else WEEK_CHARS) + MUST_CHARS * max(0, musts - FEW_MUSTS)


# ---- a day -----------------------------------------------------------------------------------------------------------
def says_day(text: str, day: date, *, month: bool, today: date, alone: bool = False) -> bool:
    """A date in any form Core knows, one of a span or of a list too; in a week also the weekday, "today" and
    "tomorrow"; in a month the number alone ("the 14th"), but no weekday, for there are four of each. `alone`: a span of
    more than three days does not say it, nor do its ends: that guests stay from Monday to Sunday is no bill's day."""
    text = _plain(text)
    spans = _spans(text, list(_dates(text, day)))
    if any(first <= day <= last for first, last in _single(spans, lambda a, b: (b - a).days, alone)):
        return True
    if month:
        return str(day.day) in {each[1] for each in _of_month().finditer(text)}
    found = set(_WORD.findall(text))
    near = {
        "today": today, "tomorrow": today + timedelta(days=1), "after_tomorrow": today + timedelta(days=2)
    }  # fmt: skip
    if any(near[key] == day and found & day_joins()[key] for key in near):
        return True
    numbers = weekday_numbers()
    named = [(each.start(), each.end(), at := numbers[each[0]], at) for each in _weekday().finditer(text)]
    return any(
        day.weekday() in {(first + step) % 7 for step in range((last - first) % 7 + 1)}
        for first, last in _single(_spans(text, named), lambda a, b: (b - a) % 7, alone)
    )


def _single[Day](
    spans: Iterator[tuple[int, int, Day, Day]], days: Callable[[Day, Day], int], alone: bool
) -> list[tuple[Day, Day]]:
    """What is named, `alone` without the long spans and what stands within the words of one."""
    named = list(spans)
    long = [(start, end) for start, end, first, last in named if alone and days(first, last) >= LONG_SPAN]
    return [
        (first, last) for start, end, first, last in named
        if not any(since <= start and end <= until for since, until in long)
    ]  # fmt: skip


def _plain(text: str) -> str:
    return re.sub("[\u02bc\u2019]", "'", text).lower()


def _either(words: Collection[str]) -> str:
    return "(?:" + "|".join(sorted(map(re.escape, words), key=len, reverse=True)) + ")"


@functools.cache
def _weekday() -> re.Pattern[str]:
    return re.compile(rf"\b{_either(weekday_numbers())}(?!\w)")


@functools.cache
def _of_month() -> re.Pattern[str]:
    """A number that is a day of the month: "the 14th", with a dash and an ending ("14-day" has none), or with the
    language's own word."""
    ending = rf"(?:{_DASH}[^\W\d_a-z]{{1,3}}|st|nd|rd|th|\s+{_either(day_joins()['of_month'])})(?!\w)"
    return re.compile(rf"(?<![\w.:-])(\d{{1,2}}){ending}")


@functools.cache
def _to() -> re.Pattern[str]:
    return re.compile(rf"\s*(?:{_DASH}|\b{_either(day_joins()['to'])}\b)\s*")


@functools.cache
def _written() -> tuple[re.Pattern[str], ...]:
    """The days of one month in words, before and after its name, and a date in figures, perhaps a span's whose first
    end leaves its month out."""
    month = f"(?P<month>{_either(month_words())})(?!\\w)\\.?"
    ending = rf"(?:{_DASH}?[^\W\d_]{{1,3}}(?!\w)|\.(?!\d))?"  # "29th", "29."
    join = rf"\s*(?:{_DASH}|,|\b{_either(day_joins()['to'] | day_joins()['and'])}\b)\s*"
    days = rf"(?P<days>\d{{1,2}}(?!\d){ending}(?:{join}\d{{1,2}}(?!\d){ending})*)"
    year = r"(?:,?\s+(?P<year>\d{4})(?!\d))?"
    return (
        re.compile(rf"(?<![\w.:]){days}\s+(?:of\s+)?{month}{year}"),
        re.compile(rf"\b{month}\s+{days}(?!:\d){year}"),
        re.compile(
            rf"(?<![\w.:])(?:(?P<from>\d{{1,2}})\.?\s*{_DASH}\s*)?(?P<day>\d{{1,2}})\.(?P<number>\d{{1,2}})(?!\d)"
            r"(?:\.(?P<year>\d{4}|\d\d)(?!\d))?"
        ),
        re.compile(r"(?<!\d)(?P<year>\d{4})-(?P<number>\d\d)-(?P<day>\d\d)(?!\d)"),
    )


def _dates(text: str, near: date) -> Iterator[tuple[int, int, date, date]]:
    """Each date the text has, as where it stands and its first and last day; one without a year is of the year that
    brings it nearest to `near`."""
    for pattern in _written():
        for found in pattern.finditer(text):
            parts = found.groupdict()
            number = month_words()[parts["month"]] if parts.get("month") else int(parts["number"])
            year = None if parts.get("year") is None else int(parts["year"]) + (2000 if len(parts["year"]) == 2 else 0)
            if parts.get("days"):
                days, joined = re.findall(r"\d+", parts["days"]), _joined(parts["days"])
            else:
                days = [each for each in (parts.get("from"), parts["day"]) if each]
                joined = [True] * (len(days) - 1)
            known = [_date(int(each), number, year, near) for each in days]
            for at, (one, other) in enumerate(itertools.pairwise(known)):
                if joined[at] and one is not None and other is not None and one <= other:
                    yield found.start(), found.end(), one, other
            for one in known:
                if one is not None:
                    yield found.start(), found.end(), one, one


def _joined(days: str) -> list[bool]:
    """Between each two numbers: whether they are the ends of a span."""
    between = re.split(r"\d+", days)[1:-1]
    to = day_joins()["to"]
    return [bool(re.search(rf"{_DASH}\s*$", each) or set(_WORD.findall(each)[-1:]) & to) for each in between]


def _date(day: int, month: int, year: int | None, near: date) -> date | None:
    found = []
    for each in (near.year - 1, near.year, near.year + 1) if year is None else (year,):
        try:
            found.append(date(each, month, day))
        except ValueError:
            continue
    return min(found, key=lambda one: abs((one - near).days), default=None)


def _spans[Day](text: str, named: Sequence[tuple[int, int, Day, Day]]) -> Iterator[tuple[int, int, Day, Day]]:
    """Each day or span named, with where it stands, and what lies between two that stand next to each other as the
    ends of one."""
    for begin, end, first, last in named:
        yield begin, end, first, last
        for start, stop, _, until in named:
            if end <= start and _to().fullmatch(text, end, start):
                yield begin, stop, first, until


def days_in(text: str, near: date) -> list[tuple[int, int, date]]:
    """Each day that the text writes as a date, with where it stands."""
    return [(start, end, first) for start, end, first, last in _dates(_plain(text), near) if first == last]


def weekdays_in(text: str) -> list[tuple[int, int, int]]:
    """Each weekday named in any language Core knows, Monday 0, with where it stands."""
    return [(found.start(), found.end(), weekday_numbers()[found[0]]) for found in _weekday().finditer(_plain(text))]


# ---- a thing ---------------------------------------------------------------------------------------------------------
def has_trace(text: str, thing: str) -> bool:
    """A word that names the thing stands in the text, in some form; an everyday one counts only when it has no other.
    A thing without any word to look for has one."""
    small = little_words() | day_glue() | month_words().keys() | weekday_words()
    words = {word for word in _WORD.findall(normalize(thing)) if len(word) > 2 and word.isalpha()} - small
    wanted = words - common_words() or words
    there = {bare(word) for word in _WORD.findall(normalize(text))}
    return not wanted or any(said_as(bare(word), one) for word in wanted for one in there)


# ---- what nobody listed ----------------------------------------------------------------------------------------------
def _times(text: str) -> Iterator[tuple[str, bool]]:
    """Each clock time in figures as HH:MM, and whether it says which half of the day it is in."""
    for found in _TIME.finditer(text):
        hour, minute, half = int(found[1] or found[4]), int(found[2] or 0), (found[3] or found[5] or "").lower()
        if hour > (12 if half else 23):
            continue
        hour = hour % 12 + (12 if half == "p" else 0) if half else hour
        yield f"{hour:02d}:{minute:02d}", bool(half) or hour > 12


def times_at(text: str) -> list[tuple[int, int]]:
    """Where a clock time in figures stands."""
    return [found.span() for found in _TIME.finditer(text) if times_in(found[0])]


def times_in(text: str) -> set[str]:
    return {time for time, _ in _times(text)}


def strange_times(text: str, allowed: Collection[str]) -> list[str]:
    """The clock times that no listed thing has. "6:30" may be the evening's."""
    known = set(allowed) | {f"{int(time[:2]) % 12:02d}{time[2:]}" for time in allowed}
    return list(dict.fromkeys(time for time, sure in _times(text) if time not in (set(allowed) if sure else known)))


def strange_words(text: str, listed: Sequence[str]) -> list[str]:
    """The links, and the numbers of five digits or more however they are spaced, that no listed thing has: they would
    be a stranger's, out of a paper."""
    said = "\n".join(listed).lower()
    links = [found[0].rstrip(".,;:!?)") for found in _LINK.finditer(text)]
    rest = _NO_NUMBER.sub("|", _LINK.sub("|", text))
    digits = ["".join(re.findall(r"\d", found[0])) for found in _NUMBER.finditer(said)]
    numbers = [
        found[0] for found in _NUMBER.finditer(rest)
        if len(one := "".join(re.findall(r"\d", found[0]))) >= LONG_DIGITS and one not in digits
    ]  # fmt: skip
    return list(dict.fromkeys([*(link for link in links if link.lower() not in said), *numbers]))
