"""#881: the words of the answer to a "Not needed" that keeps a thing: its short name and the days of its reminders,
as a person would say them."""

from __future__ import annotations

import itertools
import re
from collections.abc import Sequence
from datetime import date, datetime, timedelta

from .locale import Locale

SHORT = 30  # characters: a text no longer than this is its own name
LONGEST = 60  # and no name is longer
NAMED = 3  # times said one by one; of more, only the first
_QUOTED = re.compile('\u00ab[^\u00bb]*\u00bb|\u201e[^\u201c\u201d]*[\u201c\u201d]|\u201c[^\u201d]*\u201d|"[^"]*"')
_QUOTE = re.compile('[\u00ab\u00bb\u201e\u201c\u201d"]')
# where a name ends and its details begin; a full stop only after a whole word, not after "Dr"
_STOP = re.compile(r"[,;]\s|\s\(|\s[-\u2013\u2014]\s|(?<=[^\W\d_]{4})\.\s")
_LETTER = re.compile(r"[^\W\d_]")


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
