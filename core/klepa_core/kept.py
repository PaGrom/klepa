"""#881: the words of the answer to a "Not needed" that keeps a thing: its short name and the days of its reminders,
as a person would say them."""

from __future__ import annotations

import functools
import itertools
import re
from collections.abc import Collection, Sequence
from datetime import date, datetime, timedelta

from .locale import Locale, day_glue, month_words

SHORT = 30  # characters: a text no longer than this is its own name
LONGEST = 60  # and no name is longer
NAMED = 3  # times said one by one; of more, only the first
_QUOTED = re.compile('\u00ab[^\u00bb]*\u00bb|\u201e[^\u201c\u201d]*[\u201c\u201d]|\u201c[^\u201d]*\u201d|"[^"]*"')
_QUOTE = re.compile('[\u00ab\u00bb\u201e\u201c\u201d"]')
# where a name ends and its details begin; a full stop only after a whole word, not after "Dr"
_STOP = re.compile(r"[,;]\s|\s\(|\s[-\u2013\u2014]\s|(?<=[^\W\d_]{4})\.\s")
_LETTER = re.compile(r"[^\W\d_]")
_GONE = "\0"  # where a day or an hour stood
_END = r"(?![\w:]|[.,-]\d)"


@functools.cache
def _day_said(day: date) -> re.Pattern[str]:
    """A day in a text: in figures, or with its month in words of any language Core knows; one with another year is
    another day ("born on 5 February 1990")."""
    number, year = f"0?{day.day}", rf"(?:{day.year}|{day.year % 100:02d})"
    names = sorted((word for word, month in month_words().items() if month == day.month), key=len, reverse=True)
    month = rf"(?:{'|'.join(map(re.escape, names))})\b\.?"
    its_year = rf"(?:,?\s+{day.year}\b(?:\s*[^\W\d_]\.)?|(?!,?\s+\d{{4}}\b))"
    ways = [
        rf"{day.isoformat()}",
        rf"{number}\.0?{day.month}(?:\.{year}|\.(?!\d))?{_END}",
        rf"{number}(?:[^\W\d_]{{1,2}}\b|\.)?\s+(?:of\s+)?{month}{its_year}",
        rf"{month}\s+{number}(?:[^\W\d_]{{2}})?\b(?![:.]\d){its_year}",
    ]
    return re.compile(rf"(?<![\w:])(?<!\d[.,-])(?:{'|'.join(ways)})", re.IGNORECASE)


@functools.cache
def _tidy() -> tuple[tuple[re.Pattern[str], str], ...]:
    """What goes with a day or an hour that went: the small words before it, a bracket around it, the comma at it."""
    glue = "|".join(sorted(day_glue(), key=len, reverse=True))
    return (
        (re.compile(rf"(?:\b(?:{glue})\b[\s,]*)+{_GONE}", re.IGNORECASE), _GONE),
        (re.compile(rf"{_GONE}(?:[\s,]*{_GONE})+"), _GONE),
        (re.compile(rf"\(\s*{_GONE}\s*\)"), _GONE),
        (re.compile(rf"^\s*{_GONE}[\s,.;:\u2013\u2014-]*"), ""),
        (re.compile(rf"[\s,;:\u2013\u2014-]*{_GONE}(?=\s*(?:[,.;:!?)]|$))"), ""),
        (re.compile(rf"\s*{_GONE}\s*"), " "),
    )


def timeless(text: str, days: Collection[date], hours: Collection[str]) -> str:
    """#943: a thing's name without its own day and hour, which are fields of its and may move ("Dentist, 5 February at
    10:00, room 12" is "Dentist, room 12"). As it was when nothing else is left of it."""
    left = text
    for day in days:
        left = _day_said(day).sub(_GONE, left)
    for hour in hours:
        one, minute = hour.split(":")[:2]
        until = r"(?:\s*[-\u2013]\s*\d{1,2}:\d{2})?"
        left = re.sub(rf"(?<![\d:.])0?{int(one)}:{minute}{until}(?![\d:])", _GONE, left)
    if left == text:
        return text
    for what, instead in _tidy():
        left = what.sub(instead, left)
    return left.strip() if _LETTER.search(left) else text


def brief(text: str) -> str:
    """A thing's short name: a long text up to its first detail ("the play, the theatre, the row and the seat"), but
    never from inside quotes, never figures alone, and one word alone only before a comma or a bracket: "Prof." and
    "Pay - the bill" go on."""
    whole = " ".join(text.split())
    whole = whole.rstrip(" .,;") or whole
    if len(whole) <= SHORT:
        return whole
    quoted = [found.span() for found in _QUOTED.finditer(whole)]
    name = whole
    for stop in _STOP.finditer(whole):
        before = whole[: stop.start()]
        goes_on = " " not in before and stop.group().strip() not in tuple(",;(")
        if _LETTER.search(before) and not goes_on and not any(a < stop.start() < b for a, b in quoted):
            name = before.rstrip(" .,;")
            break
    if len(name) <= LONGEST:
        return name
    name = name[: LONGEST - 1].rsplit(" ", 1)[0]
    for start in (a for a, b in quoted if a < len(name) < b):  # no half of what is in quotes
        name = name[:start] or name[1:]
    return name.rstrip(" .,;") + "\u2026"


def nested(name: str, pair: str) -> str:
    """The name to stand in quotes, its own quotes as `pair`, the language's inner ones."""

    def inner(found: re.Match[str]) -> str:
        before = name[: found.start()][-1:]
        return pair[0] if not before or before.isspace() or before in "([-" else pair[1]

    return _QUOTE.sub(inner, name)


def days(locale: Locale, moments: Sequence[datetime], now: datetime, more: bool = False) -> str:
    """When these reminders come, all in the family's zone: the days in words, the hour only of today's. `more`: a
    repeat goes on after them; then, and when there are many, only the first is said."""
    today, listed = now.date(), locale.text("nudge_and")

    def joined(parts: Sequence[str]) -> str:
        return listed.join([", ".join(parts[:-1]), parts[-1]] if len(parts) > 1 else parts)

    hours = sorted({f"{max(one, now):%H:%M}" for one in moments if one.date() <= today})
    later = sorted({one.date() for one in moments if one.date() > today})
    if more or len(hours) + len(later) > NAMED:
        more, hours, later = True, hours[:1], [] if hours else later[:1]
    said = [locale.text("days_today").format(times=joined(hours))] if hours else []
    if later and later[0] == today + timedelta(days=1):
        said.append(locale.text("days_tomorrow"))
        later = later[1:]
    months = locale.service_text("card_months").split(", ")
    for (year, month), its in itertools.groupby(later, key=lambda day: (day.year, day.month)):
        dates = list(its)
        named = months[month - 1] + (f" {year}" if (dates[0] - today).days >= 365 else "")
        numbers = joined([locale.text("days_day").format(day=day.day) for day in dates])
        said.append(locale.text("days_month").format(days=numbers, month=named))
    when = joined(said)
    return locale.text("days_more").format(when=when) if more else when


def day_word(locale: Locale, day: date, today: date, *, plain: bool = False) -> str:
    """A day as said in a sentence: today, tomorrow, or its date; `plain`: the date alone, as in a span."""
    months = locale.service_text("card_months").split(", ")
    month = months[day.month - 1] + (f" {day.year}" if abs((day - today).days) >= 365 else "")
    named = locale.text("day_plain").format(day=day.day, month=month)
    if plain:
        return named
    if day == today:
        return locale.text("day_today")
    if day == today + timedelta(days=1):
        return locale.text("days_tomorrow")
    return locale.text("day_on").format(day=named)


def span(locale: Locale, first: date, last: date, today: date, at: str | None = None) -> str:
    """From one day to another as said in a sentence, the month once when both are of it; `at`: its hour."""
    text, end = locale.text, day_word(locale, last, today, plain=True)
    start = day_word(locale, first, today, plain=True)
    if at is not None:
        start = text("day_at").format(day=start, time=at)
    elif (first.year, first.month) == (last.year, last.month):
        start = text("days_day").format(day=first.day)
    start = text("day_from_second" if first.day == 2 else "day_from").format(day=start)
    return text("day_span").format(first=start, last=end)


def times(locale: Locale, moments: Sequence[datetime], now: datetime, more: bool = False) -> str:
    """When these reminders come, each with its hour (#874). `more`: as in `days`."""
    coming, listed = sorted(set(moments)), locale.text("nudge_and")
    if more or len(coming) > NAMED:
        more, coming = True, coming[:1]
    said = [
        locale.text("day_at").format(day=day_word(locale, one.date(), now.date()), time=f"{one:%H:%M}")
        for one in coming
    ]
    when = listed.join([", ".join(said[:-1]), said[-1]] if len(said) > 1 else said)
    return locale.text("days_more").format(when=when) if more else when
