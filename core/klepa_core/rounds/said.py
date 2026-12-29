"""What may stand in a find (#638): no link, no number to call or to pay to, and no day, time, sum or other number that
was not in what the look was shown. Each check gives the reason as the model reads it, or None.

A rule cannot see that a day stands beside the wrong thing. It sees one that stands nowhere. Nor does it read a number
written out in words, or "in a week".
"""

from __future__ import annotations

import functools
import re
import unicodedata
from dataclasses import dataclass
from datetime import date, timedelta

from ..host.websearch import unhidden
from ..kept import names_day
from ..locale import available_locales, day_glue, day_joins, figure_words, load_locale, money_words
from ..payments import numbers_at, written_numbers
from ..week_check import days_in, strange_times, strange_words, times_at, times_in, weekdays_in

MOST_CHARS = 500
_WORD = re.compile(r"\w+")
_HOUR = re.compile(r"(?<![\d.,:])([01]?\d|2[0-3])(?:[.h]([0-5]\d))?(?![.,:]?\d)")
_POINTED = re.compile(r"(\d{1,2})\.([0-5]\d)")
_FIGURES = re.compile(r"\d+")
_FORGOTTEN = re.compile(r"(?<=[^\W\d_])\.(?=([^\W\d_])[^\W\d_]{3,}(?!/))")
_MARK = re.compile(r"^\s*[a-z]?\d+\. ", re.MULTILINE)  # a matter's number in the picture
_CONTACT = re.compile(  # what Telegram makes a press of, or a person reads as an address
    r"://\S*|(?<!\w)@\w+|(?<![\w/$€£₽₴%])/[a-z]\w*|(?<=[$€£₽₴%])/[a-z]+[_\d]\w*|[^\s.,;:!?()\"]*[^\W_]\.[^\W\d_]{2,}\S*"
    r"|\w+\s+\.\s*[^\W\d_]{2,}|\w+\s*[\[({]\s*(?:\.|dot|at)\s*[\])}]\s*\w+|\w+\s+dot\s+\w+",
    re.IGNORECASE,
)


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

    @functools.cached_property
    def numbers(self) -> set[str]:
        """However each is written, its figures alone, and how many days it is to each day that was named."""
        away = {str(abs((day - self.today).days)) for day in self.days}
        return {*written_numbers(self.text), *(str(int(one)) for one in _FIGURES.findall(self.text)), *away}

    @functools.cached_property
    def sums(self) -> set[str]:
        """What may be one: written as money, or a number that is none of a day, a time or a matter."""
        money = {
            number for start, end, number, sure in numbers_at(self.text) if sure or _counts_money(self.text, start, end)
        }
        rest = _MARK.sub(" ", _blank(self.text, _days_and_times(self.text, self.today)))
        return money | set(written_numbers(rest))

    def has(self, day: date) -> bool:
        return day in self.days or names_day(self.text, day)


def tidy(text: str) -> str:
    """One paragraph, for a line below it is Core's; and the space that was forgotten behind a full stop, without which
    two sentences would be read as a link. Not before a Latin or a short word, which may be the end of one."""
    text = " ".join(text.replace("**", "").split())
    return _FORGOTTEN.sub(lambda stop: ". " if stop[1].isupper() and not stop[1].isascii() else ".", text)


def wrong(text: str, seen: Seen) -> str | None:
    """The first thing that keeps this text from going out."""
    if not text:
        return "text: say what it is"
    if len(text) > MOST_CHARS:
        return f"text: at most {MOST_CHARS} characters, it has {len(text)}"
    text = _folded(text)
    checks = (_cores, _links, _days, _times, _numbers, _words)
    return next((why for check in checks if (why := check(text, seen)) is not None), None)


def rests(text: str, seen: Seen) -> bool:
    """Whether every day, time and number of it is among what was shown."""
    text = _folded(text)
    return not any(check(text, seen) for check in (_days, _times, _numbers))


def _folded(text: str) -> str:
    """As it is read: no sign that is not seen, and one form of each letter, figure and point."""
    return unicodedata.normalize("NFKC", unhidden(text))


@functools.cache
def _own_lines() -> tuple[str, ...]:
    lines = []
    for code in available_locales():
        text = load_locale(code).text
        lines += [text("find_from").partition("{")[0].strip(), text("find_new_sender").strip(" .")]
    return tuple(line.casefold() for line in lines)


def _cores(text: str, seen: Seen) -> str | None:
    """Where it is from says Core alone."""
    if any(line in text.casefold() for line in _own_lines()):
        return "text: where it is from is Core's to add, not yours"
    return None


def _links(text: str, seen: Seen) -> str | None:
    sums = {number for number, money in written_numbers(text).items() if money}
    hints = "\n".join(seen.hints).lower()
    contacts = [found[0].rstrip(".,;:!?)") for found in _CONTACT.finditer(text)]
    strange = [one for one in contacts if one.lower() not in hints]
    for one in [*strange, *strange_words(text, seen.hints)]:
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


def _numbers(text: str, seen: Seen) -> str | None:
    """Every number but those of the days and times, which have checks of their own. A sum is held against less: a day
    of the month or the number of a matter is no sum."""
    spans = _days_and_times(text, seen.today)
    text = _blank(text, spans)
    strange, spans = [], []
    for start, end, number, money in numbers_at(text):
        time = _POINTED.fullmatch(text, start, end)
        known = seen.sums if money or _counts_money(text, start, end) else seen.numbers
        if number not in known and not (time and f"{int(time[1]):02d}:{time[2]}" in seen.times):
            strange.append(text[start:end])
        spans.append((start, end))
    strange += [one for one in _FIGURES.findall(_blank(text, spans)) if str(int(one)) not in seen.numbers]
    return f"text: a number that stands in nothing you were shown: {', '.join(strange)}" if strange else None


def _days_and_times(text: str, today: date) -> list[tuple[int, int]]:
    return [(start, end) for start, end, _ in days_in(text, today)] + times_at(text)


def _blank(text: str, spans: list[tuple[int, int]]) -> str:
    for start, end in spans:
        text = text[:start] + " " * (end - start) + text[end:]
    return text


@functools.cache
def _currency() -> re.Pattern[str]:
    words = "|".join(sorted(map(re.escape, money_words()), key=len, reverse=True))
    return re.compile(rf"(?<!\w)(?:{words})(?!\w)", re.IGNORECASE)


def _counts_money(text: str, start: int, end: int) -> bool:
    """A currency's word stands beside this number, with at most a few signs between."""
    near = [(start - found.end(), text[found.end() : start]) for found in _currency().finditer(text[:start])]
    near += [(found.start(), text[end : end + found.start()]) for found in _currency().finditer(text[end:])]
    return any(far <= 4 and not any(map(str.isalnum, between)) for far, between in near)


@functools.cache
def _figure_words() -> str:
    return "|".join(sorted(map(re.escape, figure_words()), key=len, reverse=True))


def _words(text: str, seen: Seen) -> str | None:
    """A sum or a number to call that is written out cannot be compared. Only what begins like one of the ten figures is
    known as a number here."""
    sums = re.compile(rf"(?<!\w)(?:{_figure_words()})\w*\s+{_currency().pattern}", re.IGNORECASE)
    calls = re.compile(rf"(?<!\w)(?:(?:{_figure_words()})(?:[\s,-]+|(?!\w))){{5}}", re.IGNORECASE)
    found = sums.search(text) or calls.search(text)
    return None if found is None else f"text: a number stands in figures, as you read it: {found[0].strip()}"
