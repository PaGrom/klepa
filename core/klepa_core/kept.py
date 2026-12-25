"""#881: the words of the answer to a "Not needed" that keeps a thing: its short name and the days of its reminders,
as a person would say them."""

from __future__ import annotations

import functools
import itertools
import re
from collections.abc import Collection, Sequence
from datetime import date, datetime, timedelta

from .locale import Locale, day_glue, month_words, weekday_words

SHORT = 30  # characters: a text no longer than this is its own name
LONGEST = 60  # and no name is longer
NAMED = 3  # times said one by one; of more, only the first
_QUOTED = re.compile('\u00ab[^\u00bb]*\u00bb|\u201e[^\u201c\u201d]*[\u201c\u201d]|\u201c[^\u201d]*\u201d|"[^"]*"')
_QUOTE = re.compile('[\u00ab\u00bb\u201e\u201c\u201d"]')
# where a name ends and its details begin; a full stop only after a whole word, not after "Dr"
_STOP = re.compile(r"[,;]\s|\s\(|\s[-\u2013\u2014]\s|(?<=[^\W\d_]{4})\.\s")
_LETTER = re.compile(r"[^\W\d_]")
_DASH = "\\s*[-\\u2013\\u2014]\\s*"


@functools.cache
def _day_said(day: date) -> tuple[re.Pattern[str], re.Pattern[str]]:
    """A day in a text: with its year, or its month in words of any language Core knows; and in bare figures ("5.02"),
    which may as well be a sum or a room. One with another year is another day ("born on 5 February 1990")."""
    number, year = f"0?{day.day}", rf"(?:{day.year}|{day.year % 100:02d})"
    names = sorted((word for word, month in month_words().items() if month == day.month), key=len, reverse=True)
    month = rf"(?:{'|'.join(map(re.escape, names))})\b\.?"
    its_year = rf"(?:,?\s+{day.year}\b(?:\s*[^\W\d_]\.)?|(?!,?\s+\d{{4}}\b))"
    before, end = r"(?<![\w:/])(?<!\d[.,-])", r"(?![\w:/]|[.,-]\d)"
    ways = [
        rf"{day.isoformat()}{end}",
        rf"{number}\.0?{day.month}\.{year}{end}",
        rf"{number}(?:[^\W\d_]{{1,2}}\b|\.)?\s+(?:of\s+)?{month}{its_year}",
        rf"{month}\s+{number}(?:[^\W\d_]{{2}})?\b(?![:.]\d){its_year}",
    ]
    bare = rf"{number}\.0?{day.month}(?:\.(?!\d))?{end}"
    return re.compile(rf"{before}(?:{'|'.join(ways)})", re.IGNORECASE), re.compile(before + bare)


def names_day(text: str, day: date) -> bool:
    """A text of some length, a letter, says this day somewhere."""
    return any(way.search(text) for way in _day_said(day))


def _hour_said(hour: str) -> re.Pattern[str]:
    one, minute = (int(part) for part in hour.split(":")[:2])
    half = r"(?!\s?p\.?m\b)(?:\s?a\.?m\b\.?)?" if one < 12 else ""
    return re.compile(rf"(?<![\d:.])0?{one}:{minute:02d}(?![\d:]){half}", re.IGNORECASE)


@functools.cache
def _around() -> tuple[re.Pattern[str], re.Pattern[str], re.Pattern[str], re.Pattern[str]]:
    """What stands before a day or an hour and goes with it, one small word and a weekday; what joins two of them; and
    how a text goes on, or came, when it is one end of a span whose other end the thing does not know."""
    glue, weekday = (
        f"(?:{'|'.join(sorted(map(re.escape, words), key=len, reverse=True))})"
        for words in (day_glue(), weekday_words())
    )
    return (
        re.compile(rf"\b(?:(?:{glue}\s+)?{weekday}\b[.,]?\s*(?:{glue}\s+)?|{glue}\s+)$", re.IGNORECASE),
        re.compile(rf"(?:[\s,]*(?:\b{glue}\s+)?|{_DASH})", re.IGNORECASE),
        re.compile(
            rf"(?:{_DASH}|\s+{glue}\s+)(?:\d{{1,2}}:\d\d|\d{{1,2}}(?![\d:]))|{_DASH}[^\W\d_]+\s\d", re.IGNORECASE
        ),
        re.compile(rf"(?:\d{{1,2}}:\d\d(?:{_DASH}|\s+{glue}\s+)|\d\S*(?:\s+\w+)?{_DASH})$", re.IGNORECASE),
    )


def _said_in(text: str, days: Collection[date], hours: Collection[str]) -> list[tuple[int, int]]:
    """Where a text says these days and hours, those next to each other as one, with the small words before them. Only
    where they surely stand as such: not one end of a longer span, nor what goes on as a name ("the 10:00 train")."""
    lead, join, on, came = _around()
    clocks = {found.span() for hour in hours for found in _hour_said(hour).finditer(text)}
    sure = clocks | {found.span() for day in days for found in _day_said(day)[0].finditer(text)}
    starts = {start for start, _ in sure}
    ends = {end for _, end in sure}
    whole = set()
    for start, end in sure:
        goes_on, came_from = on.match(text, end), came.search(text[:start])
        other = goes_on is not None and not any(end < one < goes_on.end() for one in starts)
        if not other and not (came_from is not None and not any(came_from.start() < one <= start for one in ends)):
            whole.add((start, end))
    for start, end in {found.span() for day in days for found in _day_said(day)[1].finditer(text)}:
        head, after = text[:start].rstrip(), text[end:]
        joined = join.match(text, end)
        with_its_hour = any(joined is not None and one == joined.end() for one, _ in whole & clocks)
        stands = not head or head[-1] in ",;:(-\u2013\u2014" or lead.search(text[:start]) is not None
        if with_its_hour or (stands and _ENDS.match(after)):
            whole.add((start, end))
    found: list[tuple[int, int]] = []
    for start, end in sorted(whole):
        if found and join.fullmatch(text, found[-1][1], start):
            found[-1] = (found[-1][0], end)
        else:
            found.append((start, end))
    placed = []
    for start, end in found:
        small = lead.search(text[:start])
        first = start if small is None else small.start()
        head = text[:first].rstrip()
        if small is not None or not head or head[-1] in ",;:(-\u2013\u2014" or _ENDS.match(text[end:]):
            placed.append((first, end))
    return placed


_ENDS = re.compile("\\s*(?:$|[.,;:!?)]|[-\\u2013\\u2014]\\s)")
_EDGE = " ,;:-\u2013\u2014"


def timeless(text: str, days: Collection[date], hours: Collection[str]) -> str:
    """#943: a thing's name without its own day and hour, which are fields of its and may move ("Dentist, 5 February at
    10:00, room 12" is "Dentist, room 12"). As it was when nothing else is left of it."""
    while (left := _without(text, days, hours)) != text:  # what is left is left for good: a refusal gives it once
        text = left
    return text


def _without(text: str, days: Collection[date], hours: Collection[str]) -> str:
    left = text
    for start, end in reversed(_said_in(text, days, hours)):
        before, after = left[:start].rstrip(), left[end:]
        if before.endswith("(") and after.lstrip().startswith(")"):
            before, after = before[:-1].rstrip(), after.lstrip()[1:]
        if not before:
            left = after.lstrip(_EDGE + ".")
        elif _ENDS.match(after):
            left = before.rstrip(_EDGE) + after.rstrip()
        else:
            left = f"{before} {after.lstrip()}"
    return left if _LETTER.search(left) else text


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
