"""Stage 4a: when a reminder comes (spec 6.3): repeat rules in the family's zone, clock changes, quiet hours.

A rule gives local dates; each is joined with the reminder's local time and placed in the zone with `fold=0`: a time
the clock skips (spring) comes that much later, and a time it repeats (autumn) is its first occurrence, so it fires
once. A month without the rule's day has it on its last day, for a monthly rule and one every N months (#591: a bill on
the 31st is due in February too); a yearly 29 February is the 28th in other years.

A reminder comes `lead` days before each date of its rule (#265): its dates are the rule's, from `start + lead`, each
less the lead. For a one-off `start` is already the day it comes. The lead is below the rule's smallest gap, so the
occurrence a firing stands for is the rule's first date on or after the firing's day.
"""

from __future__ import annotations

import calendar
import itertools
import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

KINDS = ("once", "daily", "weekly", "monthly", "yearly", "days", "weeks", "months")
_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
WEEKDAY_NAMES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")  # what the model names a repeat's days by (#596)
_MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
           "November", "December")  # fmt: skip
FLEXIBLE = {"morning": time(9), "day": time(13), "evening": time(19)}  # the owner's times (2026-12-04)
DEFAULT_TIME = time(9)  # a day with no time
_HORIZON_YEARS = 5  # how far ahead a next occurrence is looked for
OFTEN_DAYS = 7  # a rule more often than this is listed once, at the top (#585)


@dataclass(frozen=True)
class Rule:
    kind: str
    every: int = 1
    weekdays: tuple[int, ...] = ()  # 0 is Monday
    day: int | None = None
    month: int | None = None

    @staticmethod
    def parse(spec: dict[str, object]) -> Rule:
        kind = spec.get("kind")
        if kind not in KINDS:
            raise ValueError(f"repeat kind must be one of {', '.join(KINDS)}")
        every = 1 if spec.get("every") is None else spec["every"]  # null is as if left out (#208)
        if not isinstance(every, int) or isinstance(every, bool) or not 1 <= every <= 366:
            raise ValueError("every must be 1 to 366")
        raw = spec.get("weekdays") or []
        if not isinstance(raw, list) or not all(isinstance(d, int) and 0 <= d <= 6 for d in raw):
            raise ValueError("weekdays are 0 (Monday) to 6 (Sunday)")
        weekdays = tuple(sorted(set(raw)))
        if kind == "weekly" and not weekdays:
            raise ValueError("a weekly repeat needs its weekdays")
        day, month = spec.get("day"), spec.get("month")
        if day is not None and (not isinstance(day, int) or not 1 <= day <= 31):
            raise ValueError("day must be 1 to 31")
        if month is not None and (not isinstance(month, int) or not 1 <= month <= 12):
            raise ValueError("month must be 1 to 12")
        if every != 1 and kind in ("daily", "monthly", "yearly", "once"):
            raise ValueError("every is only for weekly, days, weeks and months")
        if kind == "monthly" and day is None:
            raise ValueError("a monthly repeat needs its day")
        if kind == "yearly" and (day is None or month is None):
            raise ValueError("a yearly repeat needs its day and month")
        return Rule(str(kind), every, weekdays, day, month)

    def to_json(self) -> str:
        return json.dumps(
            {
                "kind": self.kind,
                "every": self.every,
                "weekdays": list(self.weekdays),
                "day": self.day,
                "month": self.month,
            }
        )

    def words(self, start: date) -> str:
        """The rule in plain English for the model (#484): "yearly on 3 September", "every 60 days". `start` is the
        anchor, whose weekday or day of the month some kinds repeat on."""
        days = ", ".join(_WEEKDAYS[day] for day in self.weekdays)
        if self.kind == "once":
            return "once"
        if self.kind == "daily" or (self.kind == "days" and self.every == 1):
            return "daily"
        if self.kind == "days":
            return f"every {self.every} days"
        if self.kind == "weekly":
            return f"weekly on {days}" if self.every == 1 else f"every {self.every} weeks on {days}"
        if self.kind == "weeks":
            prefix = "weekly" if self.every == 1 else f"every {self.every} weeks"
            return f"{prefix} on {_WEEKDAYS[start.weekday()]}"
        if self.kind == "monthly":
            return f"monthly on day {self.day}"
        if self.kind == "months":
            prefix = "monthly" if self.every == 1 else f"every {self.every} months"
            return f"{prefix} on day {start.day}"
        return f"yearly on {self.day} {_MONTHS[(self.month or 1) - 1]}"

    @staticmethod
    def from_json(text: str) -> Rule:
        data = json.loads(text)
        return Rule(data["kind"], data["every"], tuple(data["weekdays"]), data["day"], data["month"])


def anchored(rule: Rule, day: date, month_day: int | None = None) -> Rule:
    """A repeat moved to a new day takes it as its day: monthly on that day, weekly on that weekday. `month_day`: its
    true day of the month, when `day` is one a short month cut (#469: the 31st on 28 February)."""
    if rule.kind == "weekly" and len(rule.weekdays) <= 1:
        return Rule("weekly", rule.every, (day.weekday(),))
    if rule.kind == "monthly":
        return Rule("monthly", day=month_day or day.day)
    if rule.kind == "yearly":
        return Rule("yearly", day=month_day or day.day, month=day.month)
    return rule


def ends_short_month(value: str) -> bool:
    """A full date that is the last day of a month shorter than 31 days: a repeat on a later day comes on it too."""
    try:
        day = date.fromisoformat(value.strip())
    except ValueError:
        return False
    return day.day < 31 and (day + timedelta(days=1)).day == 1


def month_day(rule: Rule, start: date) -> int | None:
    """The day of the month a repeat comes on, whatever a short month makes of it; None for one by days or weeks."""
    if rule.kind in ("monthly", "yearly"):
        return rule.day
    return start.day if rule.kind == "months" else None


def first_with(rule: Rule, day: date, wanted: int | None) -> date:
    """The first date of a repeat that comes on `day`: `day` itself, or for one every N months, which has its day of
    the month from its first date alone, the latest of its months before that has `wanted` (#469)."""
    if rule.kind != "months" or wanted is None or wanted == day.day:
        return day
    for back in range(1, 49):  # four years: a leap day is among them
        total = day.year * 12 + day.month - 1 - back * rule.every
        year, month = total // 12, total % 12 + 1
        if year >= 1 and calendar.monthrange(year, month)[1] >= wanted:
            return date(year, month, wanted)
    return day


def place(day: date, at: time, zone: ZoneInfo) -> datetime:
    """A local date and time as a moment: a skipped time moves forward, a repeated one is its first."""
    return datetime.combine(day, at).replace(tzinfo=zone, fold=0).astimezone(UTC).astimezone(zone)


def often(rule: Rule) -> bool:
    """A rule that comes more often than weekly (#585): a list names it once, and it is done by the hour (#964)."""
    return (
        rule.kind == "daily"
        or (rule.kind == "days" and rule.every < OFTEN_DAYS)
        or (rule.kind == "weekly" and rule.every == 1 and len(rule.weekdays) > 1)
    )


def occurrences(
    rule: Rule, start: date, at: time, zone: ZoneInfo, after: datetime, until: datetime, lead: int = 0
) -> list[datetime]:
    """The moments in (after, until]."""
    found = []
    last = until.astimezone(zone).date() + timedelta(days=1)
    for day in _firing_dates(rule, start, lead):
        if day > last:
            break
        moment = place(day, at, zone)
        if after < moment <= until:
            found.append(moment)
    return found


def next_occurrence(
    rule: Rule, start: date, at: time, zone: ZoneInfo, after: datetime, lead: int = 0
) -> datetime | None:
    first = after.astimezone(zone).date() - timedelta(days=1)
    horizon = after.astimezone(zone).date() + timedelta(days=366 * _HORIZON_YEARS)
    for day in _firing_dates(rule, max(start, first) if rule.kind == "daily" else start, lead):
        if day > horizon:
            return None
        moment = place(day, at, zone)
        if moment > after:
            return moment
    return None


def occurrence_for(rule: Rule, start: date, lead: int, day: date) -> date:
    """The occurrence a firing on `day` stands for: the rule's first date on or after it."""
    horizon = day + timedelta(days=366 * _HORIZON_YEARS)
    for found in _dates(rule, start + timedelta(days=lead)):
        if found > horizon:
            break
        if found >= day:
            return found
    return day + timedelta(days=lead)


REPEATS = ("yearly", "monthly")  # #429: what a date fact may repeat by
_FULL = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
_YEARLESS = re.compile(r"--(\d{2})-(\d{2})")
_MONTHLY = re.compile(r"---(\d{2})")


def date_parts(value: str) -> tuple[int | None, int | None, int] | None:
    """A date fact's (year, month, day): "2027-03-15", a day of the year "--03-15", a day of the month "---05"."""
    if (full := _FULL.fullmatch(value)) is not None:
        try:
            found = date(*(int(part) for part in full.groups()))
        except ValueError:
            return None
        return found.year, found.month, found.day
    if (yearless := _YEARLESS.fullmatch(value)) is not None:
        month, day = (int(part) for part in yearless.groups())
        try:
            date(2000, month, day)  # a leap year: the 29th of February is a day of the year
        except ValueError:
            return None
        return None, month, day
    if (monthly := _MONTHLY.fullmatch(value)) is not None and 1 <= int(monthly.group(1)) <= 31:
        return None, None, int(monthly.group(1))
    return None


def next_date(value: str, repeat: str | None, after: date) -> date | None:
    """A date fact's next date after `after`: a one-off's own date (whenever it is); a repeat's next day of the year
    or of the month, from its own date on when it has a year. None for a value that is no such date."""
    parts = date_parts(value)
    if parts is None:
        return None
    year, month, day = parts
    if repeat is None:
        return None if year is None or month is None else date(year, month, day)
    if repeat == "yearly" and month is not None:
        rule, start = Rule("yearly", day=day, month=month), date(year or after.year, 1, 1)
    elif repeat == "monthly" and (month is None) == (year is None):  # "---05" or a full date, not "--03-15"
        rule, start = Rule("monthly", day=day), date(year or after.year, month or after.month, 1)
    else:
        return None
    if year is not None and month is not None:
        start = date(year, month, day)
        if start > after:  # its first day still ahead (the final review's M1)
            return start
    return occurrence_for(rule, start, 0, after + timedelta(days=1))


def smallest_gap(rule: Rule, start: date) -> int | None:
    """The fewest days between two of the rule's dates (over its first 120); None for a one-off."""
    if rule.kind == "once":
        return None
    found = list(itertools.islice(_dates(rule, start), 120))
    return min((later - earlier).days for earlier, later in itertools.pairwise(found))


def in_quiet_hours(moment: datetime, quiet: tuple[time, time], zone: ZoneInfo) -> bool:
    begin, end = quiet
    clock = moment.astimezone(zone).time()
    return clock >= begin or clock < end if begin > end else begin <= clock < end


def quiet_end(moment: datetime, quiet: tuple[time, time], zone: ZoneInfo) -> datetime:
    """When the quiet hours `moment` falls in end."""
    local = moment.astimezone(zone)
    day = local.date() if local.time() < quiet[1] else local.date() + timedelta(days=1)
    return place(day, quiet[1], zone)


def _firing_dates(rule: Rule, start: date, lead: int) -> Iterator[date]:
    shift = timedelta(days=lead)
    for day in _dates(rule, start + shift):
        yield day - shift


def _dates(rule: Rule, start: date) -> Iterator[date]:
    if rule.kind == "once":
        yield start
        return
    if rule.kind in ("daily", "days"):
        step = 1 if rule.kind == "daily" else rule.every
        day = start
        while True:
            yield day
            day += timedelta(days=step)
    if rule.kind == "weeks":
        day = start
        while True:
            yield day
            day += timedelta(weeks=rule.every)
    if rule.kind == "weekly":
        monday = start - timedelta(days=start.weekday())
        week = 0
        while True:
            if week % rule.every == 0:
                for weekday in rule.weekdays:
                    day = monday + timedelta(days=weekday)
                    if day >= start:
                        yield day
            monday += timedelta(weeks=1)
            week += 1
    if rule.kind == "monthly":
        assert rule.day is not None
        year, month = start.year, start.month
        while True:
            if (day := date(year, month, min(rule.day, calendar.monthrange(year, month)[1]))) >= start:
                yield day
            year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    if rule.kind == "months":
        index = 0
        while True:
            total = start.month - 1 + index * rule.every
            year, month = start.year + total // 12, total % 12 + 1
            yield date(year, month, min(start.day, calendar.monthrange(year, month)[1]))
            index += 1
    if rule.kind == "yearly":
        assert rule.day is not None
        assert rule.month is not None
        year = start.year
        while True:
            day = date(year, rule.month, min(rule.day, calendar.monthrange(year, rule.month)[1]))
            if day >= start:
                yield day
            year += 1
