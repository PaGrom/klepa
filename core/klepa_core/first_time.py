"""When a reminder comes for the first time if its own moment has passed already: soon, never lost ("today" means today,
the owner, 2026-12-11; a day already inside its lead, #265)."""

from __future__ import annotations

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from .recurrence import FLEXIBLE, in_quiet_hours, place

FIRST_AT_ONCE_SECONDS = 10  # a repeat's first-today in the last minute before the quiet hours
QUIET_MARGIN_MINUTES = 5  # before the quiet hours, so a late tick does not hold it until the morning (review's M4)
SOON_MINUTES = 30  # "today" with every part of the day passed: within half an hour (the owner, 2026-12-11)


def soon(now: datetime, quiet: tuple[time, time], zone: ZoneInfo) -> tuple[datetime, bool]:
    """A flexible time today that has passed: the next part of the day, or, all of them passed, within half an hour,
    on the quarter; before the quiet hours begin, if they begin later today. Whether it falls in the quiet hours."""
    later = sorted(part for part in FLEXIBLE.values() if part > now.time())
    # past midnight late at night: still tonight
    moment = place(now.date(), later[0], zone) if later else _within_half_an_hour(now)
    if not in_quiet_hours(moment, quiet, zone):
        return moment, False
    if in_quiet_hours(now, quiet, zone):
        return moment, True
    edge = place(now.date(), quiet[0], zone) - timedelta(minutes=QUIET_MARGIN_MINUTES)
    if now < edge:
        return edge, False
    minute = (now + timedelta(seconds=90)).replace(second=0, microsecond=0)  # just before them (seen live at 22:56):
    if not in_quiet_hours(minute, quiet, zone):  # the next minute at least half a minute ahead
        return minute, False
    return moment, True  # their last minute: a time still ahead to ask about (the review's I1, sixth round)


def soon_before(limit: datetime, now: datetime, quiet: tuple[time, time], zone: ZoneInfo) -> datetime | None:
    """Within half an hour, when the next part of the day is after the thing itself (`limit`); None when that is too
    late too, or in the quiet hours."""
    moment = _within_half_an_hour(now)
    return moment if moment < limit and not in_quiet_hours(moment, quiet, zone) else None


def _within_half_an_hour(now: datetime) -> datetime:
    moment = (now + timedelta(minutes=SOON_MINUTES)).replace(second=0, microsecond=0)
    return moment + timedelta(minutes=-moment.minute % 15)


def at_once(now: datetime, quiet: tuple[time, time], zone: ZoneInfo) -> datetime:
    """In the last minute before the quiet hours: at once, and still before them."""
    last = place(now.date(), quiet[0], zone) - timedelta(seconds=1)
    return max(min(now + timedelta(seconds=FIRST_AT_ONCE_SECONDS), last), now + timedelta(seconds=1))
