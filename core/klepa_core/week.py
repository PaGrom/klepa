"""Stage 4b part 3 and bills PR 3: the week and month summaries (design 2026-12-21-klepa-bills-and-summaries-design.md).

Every Monday at 09:00, and on the 1st of a month, each person gets what awaits them, built from the items they see:
events at their times, what is due by its day (a bill by its open periods), what is left over, a frequent item once
at the top, and the open to-dos in one closing line; never a reminder, nor its time but where a frequent item has none
of its own. Core renders its own template; a background turn of the person's reader retells it in Klepa's words with
`write_week`, and Core sends that text only when it holds exactly the items it was given. Otherwise, or when no turn
could run, the template goes. Each person turns their summaries on, off, or off when empty by a message to Klepa.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import re
import sqlite3
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from datetime import time as time_of_day
from zoneinfo import ZoneInfo

from . import matters, whose_summaries
from .aio import sleep_or_stop
from .config import Member
from .db import transaction
from .events import EventLog
from .gatekeeper.outbox import Outbox
from .host.served import clean
from .locale import Locale
from .nudges import KEPT
from .periods import awaited, expected, guessed
from .recurrence import OFTEN_DAYS, Rule, in_quiet_hours, occurrences, often, place
from .set_before import Unsaid
from .week_check import has_trace, most_chars, says_day, strange_times, strange_words, times_in

MODES = ("on", "off", "skip_empty")
WEEK_AT = time_of_day(9)  # the owner, 2026-12-06: "on Monday morning"
WEEK_TURN_SECONDS = 600.0  # the model's one chance to write it; then Core's template goes
TEMPLATE_CHARS = 4000
TICK_SECONDS = 30.0
MONTH_LATE_DAYS = 3  # a month missed on the 1st is still sent up to the 3rd (R2.0.9)
LINES = 40  # a summary's template, cut by whole lines (R2.7)
LINE_CHARS = 600  # one thing's own line: a longer one would leave no room for the others
PLACE_ROOM = 100  # of it, for what stands around a thing's text where its line ends with whose it is (#1282)
FEW_DAYS = 3  # asked what is on this week, a repeat on no more days of it stands on each of them (the owner, #1209)
PUT_OFF_DAYS = 31  # a habit that stood still for longer begins anew: a course after the summer (#1280)
LEFT_DAYS = 14  # a to-do not done is left over this long (§5.3; a bill's unpaid periods have no cut, R2.6)
# the notes of an errand with a day, on it and after it: a trifle or not, the writer weighs it (#1209)
ONE_TIME = ("one time, on its day", "one time, not done on its day")
NOT_COME = "its bill has not come yet"
_NOON = time_of_day(12)


class WeekRefused(Exception):
    """A written week Core does not send, and why, for the turn's model."""


@dataclass(frozen=True)
class WeekItem:
    id: str  # e<item>@<day>, d<item>@<day>, p<row>, l<item>@<day>, lp<row>, f<item> or o<item>
    kind: str  # event, due, left, often or open
    day: date
    time: str | None  # HH:MM: an event's own time
    text: str
    until: date | None = None  # an often item's end
    times: tuple[str, ...] = ()  # a repeat's times of day (a course's, R3.2)
    daily: bool = False  # an often item that comes every day
    weekdays: tuple[int, ...] = ()  # a weekly item listed once: its days, 0 (Monday) to 6 (#608)
    expected: bool = False  # a bill's day that only the repeat gives (#1046)
    every: int = 0  # an often item that comes every so many days (#1209)
    days: tuple[date, ...] = ()  # the days an often item comes on, when not every day: a month's next one (#1209)
    # #1209, for a summary, from fields alone: must be told, free, or around (it lies over the whole period, and only
    # says what the time is like); "" in a row of a version before
    weight: str = ""
    say_day: date | None = None  # the day its text must have
    note: str = ""  # for the writer, what helps to weigh what is free: begun now, missed, open for long
    before: bool = False  # an often item that was there before its first day, and is only put off (#1280)
    others: tuple[str, ...] = ()  # the members whom alone it reminds, when the summary's person is none (#1282)
    awaited: bool = False  # a bill of the time whose paper has not come yet (#1285)

    def as_data(self, *, stored: bool = False) -> dict[str, object]:
        """`stored`: in a summary's row, with what only its writing needs."""
        return {
            "id": self.id,
            "kind": self.kind,
            "day": self.day.isoformat(),
            "time": self.time,
            "text": self.text,
            "until": None if self.until is None else self.until.isoformat(),
            "times": list(self.times),
            "daily": self.daily,
            "weekdays": [_WEEKDAYS[day] for day in self.weekdays],  # by name: the week tool shows them as they are
            **({"expected": True} if self.expected else {}),
            **({"every_days": self.every} if self.every else {}),
            **({"days": [day.isoformat() for day in self.days]} if self.days else {}),
            **({"weight": self.weight} if stored and self.weight else {}),
            **({"say_day": self.say_day.isoformat()} if stored and self.say_day is not None else {}),
            **({"note": self.note} if stored and self.note else {}),
            **({"before": True} if stored and self.before else {}),
            **({"others": list(self.others)} if stored and self.others else {}),
            **({"bill": "not come yet"} if self.awaited else {}),
        }

    @staticmethod
    def from_data(data: Mapping[str, object]) -> WeekItem:
        until = data.get("until")
        return WeekItem(
            str(data["id"]),
            str(data["kind"]),
            date.fromisoformat(str(data["day"])),
            None if data.get("time") is None else str(data["time"]),
            str(data["text"]),
            None if until is None else date.fromisoformat(str(until)),
            tuple(str(each) for each in _listed(data.get("times"))),
            bool(data.get("daily", False)),
            tuple(_WEEKDAYS.index(str(each)) for each in _listed(data.get("weekdays")) if str(each) in _WEEKDAYS),
            bool(data.get("expected", False)),
            int(str(data.get("every_days") or 0)),
            tuple(date.fromisoformat(str(each)) for each in _listed(data.get("days"))),
            str(data.get("weight") or ""),
            _iso(data.get("say_day")),
            str(data.get("note") or ""),
            bool(data.get("before", False)),
            tuple(str(each) for each in _listed(data.get("others"))),
            bool(data.get("bill")),
        )

    @property
    def bill(self) -> bool:
        return self.id.startswith(("p", "lp"))


def _listed(value: object) -> list[object]:
    return list(value) if isinstance(value, list) else []


def _iso(value: object) -> date | None:
    try:
        return None if not value else date.fromisoformat(str(value))
    except ValueError:
        return None


def _weekly(rule: Rule) -> bool:
    """Every week: once at the top of a month, by its day in a week (#608)."""
    return (rule.kind in ("weekly", "weeks") and rule.every == 1) or (rule.kind == "days" and rule.every == OFTEN_DAYS)


def _habit(rule: Rule | None) -> bool:
    """What comes every week or more often: a reminder tells it anyway (#1209)."""
    return rule is not None and rule.kind != "once" and (often(rule) or _weekly(rule))


def taken_off(conn: sqlite3.Connection, item: sqlite3.Row) -> bool:
    """A to-do of every day or week whose reminders were taken off, with none set since (#781, the owner: a course that
    was over was still named). It waits for nobody: no list names it as still to come. One that comes less often stays,
    for a payment is due all the same, and so do a bill, what happens by itself, and what never had a reminder."""
    if not item["todo"] or item["nudge"] or item["rule"] is None:
        return False
    rule = Rule.from_json(str(item["rule"]))
    if not (often(rule) or _weekly(rule)):
        return False
    states = {str(row[0]) for row in conn.execute("SELECT state FROM reminder WHERE item_id = ?", (item["id"],))}
    return states == {"cancelled"}  # one that came its last time is done: its thing is still to do


def _weekdays(rule: Rule, first: date) -> tuple[int, ...]:
    """A weekly rule's days: a `weekly` rule's own, else its first day's (`weeks` and `days` step from the start and
    ignore any weekdays they carry, the review of #608)."""
    return tuple(rule.weekdays) if rule.kind == "weekly" and rule.weekdays else (first.weekday(),)


def _daily(rule: Rule) -> bool:
    return (
        rule.kind == "daily"
        or (rule.kind == "days" and rule.every == 1)
        or (rule.kind == "weekly" and rule.every == 1 and len(set(rule.weekdays)) == 7)
    )


def _of_others(thing: WeekItem, others: tuple[str, ...]) -> WeekItem:
    """What another member has to do may be left out of this person's summary, but for a bill. An appointment stays as
    it is: it may be the family's though one of them is reminded (#1282)."""
    if thing.bill or thing.kind in ("event", "often"):
        return replace(thing, others=others)
    return replace(thing, others=others, weight="free", say_day=None)


def _whos(items: Sequence[WeekItem]) -> dict[str, str]:
    """By each other member that a summary's things are of, the place that stands for their name."""
    return whose_summaries.places({who for item in items for who in item.others})


def _made(item_id: str) -> int:
    """The number in an item's id: those of one moment stand in the order they were made."""
    found = re.search(r"\d+", item_id)
    return int(found[0]) if found else 0


_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_ORDER = {"often": 0, "event": 1, "due": 1, "left": 2, "open": 3}


Around = Callable[[str, date, date, Sequence[WeekItem]], str]  # of a person, a period, and the things of it


class Week:
    def __init__(
        self,
        conn: sqlite3.Connection,
        outbox: Outbox,
        locale: Locale,
        members: Mapping[str, Member],
        zone: ZoneInfo,
        quiet: tuple[time_of_day, time_of_day],
        when_empty: bool,
        events: EventLog,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.conn = conn
        self.outbox = outbox
        self.locale = locale
        self.members = members
        self.zone = zone
        self.quiet = quiet
        self.when_empty = when_empty
        self.events = events
        self.clock = clock
        # set by the app: what the time is like, for the turn that writes it (rounds/around.py)
        self.around: Around | None = None
        self.turns = False  # a reader runs background turns: else the template goes at once
        self._asked: dict[int, set[str]] = {}  # by summary: the things its text was once refused for (#1209)

    # ---- the items ---------------------------------------------------------------------------------------------------
    @staticmethod
    def monday_start(day: date) -> date:
        return day - timedelta(days=day.weekday())

    def items(
        self,
        person: str,
        start: date,
        end: date,
        *,
        left: bool,
        month: bool = False,
        by_day: bool = False,
        asked: bool = False,
        for_all: bool = False,
    ) -> list[WeekItem]:
        """What awaits the person from `start` to `end`, both whole days, from the items they see (bills PR 3): never a
        reminder, never a fact. A frequent item first, then by day and time, then what is left over, then the open
        to-dos. In a month a weekly item is frequent too (#608). `by_day`: in a week, one of
        `FEW_DAYS` at most stands on each of them instead (#1209). `asked`: the person asks, so a thing kept out of the
        summaries is told too, but not what Core once sent about a thing there is (`matters.AT_ONCE`). `for_all`: this
        is for no summary, so what is kept out of this person's alone is there (#1241)."""
        found: list[WeekItem] = []
        told, whose = f"NOT {matters.AT_ONCE}" if asked else "i.in_summary = 1", tuple[str, ...]()
        if not (asked or for_all):
            told, whose = whose_summaries.TOLD, (person,)
        unsaid = Unsaid(self.conn, person, self.clock())  # #1153
        owner = next((who for who, member in self.members.items() if member.role == "owner"), person)
        for row in self.conn.execute(
            f"SELECT i.* FROM item i WHERE i.state = 'open' AND {told} "
            "AND (i.matter_id IS NULL OR EXISTS "
            "(SELECT 1 FROM matter m WHERE m.id = i.matter_id AND m.state = 'open')) ORDER BY i.id",
            whose,
        ).fetchall():
            if not matters.item_visible(self.conn, person, row):
                continue
            try:  # one broken item leaves the rest of the summary (the final review's M2)
                things = self._of_item(
                    row,
                    unsaid.item(row) or self.locale.text("plan_no_words"),
                    start,
                    end,
                    left=left,
                    month=month,
                    by_day=by_day,
                )
                if things and not (asked or for_all):
                    others = whose_summaries.others_alone(self.conn, row, person, owner, self.members)
                    things = [_of_others(thing, others) for thing in things] if others else things
                found += things
            except (ValueError, KeyError, TypeError) as exc:
                self.events.log("week_item_failed", {"item": int(row["id"]), "error": type(exc).__name__})
        return sorted(found, key=lambda each: (_ORDER[each.kind], each.day, each.time or "99:99", _made(each.id)))

    def _of_item(
        self, row: sqlite3.Row, words: str, start: date, end: date, *, left: bool, month: bool, by_day: bool
    ) -> list[WeekItem]:
        ident, text, kind = int(row["id"]), clean(words), str(row["kind"])
        first, last = _iso(row["on_date"]), _iso(row["end_date"])
        rule = None if row["rule"] is None else Rule.from_json(str(row["rule"]))
        if taken_off(self.conn, row):
            return []
        once = kind == "task" and first is not None and (rule is None or rule.kind == "once")
        if once and first is not None and row["todo"] and (last or first) < start and not self._done(ident, first):
            once = left and (last or first) >= start - timedelta(days=LEFT_DAYS)  # else open, as any to-do
        if (kind == "task" and not once) or (row["todo"] and first is None):
            return [] if last is not None and last < start else [
                WeekItem(f"o{ident}", "open", start, None, text, weight="free",
                         note=f"open since {_named(self._day_of(row['created_at']))}")
            ]  # fmt: skip
        if first is None:
            return []
        if row["nudge"]:
            return self._bill(ident, text, start, end, left=left)
        event = kind == "event"
        if rule is not None and rule.kind != "once" and (often(rule) or (month and _weekly(rule))):
            today = self._today()
            days = [
                day for day in self._days(rule, first, start, end, last) if day >= today and not self._done(ident, day)
            ]
            times = self._times(row)
            monday = self.monday_start(start)  # by the whole week, so that a thing keeps its place to its end
            of_week = len(self._days(rule, first, monday, end, last))
            if by_day and of_week <= FEW_DAYS:
                at = str(row["at_time"]) if row["at_time"] else times[0] if times else None
                return [WeekItem(f"e{ident}@{day.isoformat()}", "event", day, at, text, times=times, weight="free")
                        for day in days]  # fmt: skip
            weekdays = _weekdays(rule, first) if (_weekly(rule) or rule.kind == "weekly") and not _daily(rule) else ()
            every = 0 if weekdays or _daily(rule) else rule.every
            # what the rhythm alone leaves open, or would say of days before the first (#1209)
            said = days if (every or first > max(start, today) if month else of_week < 7) else []
            found = [WeekItem(f"f{ident}", "often", days[0], None, text, last, times, _daily(rule), weekdays,
                              every=every, days=tuple(said[:1] if month else said),
                              weight="free", before=self._there_before(ident, first),
                              note=self._note(row, rule, first, last, start, month=month))] if days else []  # fmt: skip
            return found + self._left(ident, text, rule, first, start, last, todo=bool(row["todo"]) or kind == "due",
                                      left=left and not event and month and not often(rule))  # fmt: skip
        at = str(row["at_time"]) if event and row["at_time"] else None
        if (rule is None or rule.kind == "once") and last is not None and last > first:  # a span (§5.3.1)
            if first > end or last < start - timedelta(days=LEFT_DAYS):
                return []
            if last < start:  # a due span that ended unfinished is left over at its end (R5.1)
                if left and not event and (row["todo"] or kind == "due") and not self._done(ident, last):
                    return [WeekItem(f"l{ident}@{last.isoformat()}", "left", last, None, text, weight="must")]
                return []
            day = max(first, start)
            mark = "e" if event else "d"
            tells = first if event and first >= start else last if last <= end else None  # the day it is about
            weight = "must" if tells is not None else "around" if event else "free"
            return [WeekItem(f"{mark}{ident}@{day.isoformat()}", "event" if event else "due", day,
                             at if day == first else None, text, last, weight=weight,
                             say_day=self._ahead(tells))]  # fmt: skip
        habit = _habit(rule)
        note = ONE_TIME[0] if once else ""
        if rule is not None and habit:
            note = self._note(row, rule, first, last, start, month=month)
        found = [
            WeekItem(
                f"{'e' if event else 'd'}{ident}@{day.isoformat()}",
                "event" if event else "due",
                day,
                at,
                text,
                until=last if habit and last is not None and last <= end else None,  # it ends now
                expected=(guess := guessed(self.conn, row, day)),
                weight="free" if habit or once else "must",
                say_day=None if habit or once or guess else self._ahead(day),
                note=note,
            )
            for day in self._days(rule, first, start, end, last)
            if not self._done(ident, day)
        ]
        return found + self._left(ident, text, rule, first, start, last, todo=bool(row["todo"]) or kind == "due",
                                  left=left and not event)  # fmt: skip

    def _left(self, ident: int, text: str, rule: Rule | None, first: date, start: date, last: date | None, *,
              todo: bool, left: bool) -> list[WeekItem]:  # fmt: skip
        """A to-do's latest time in the 14 days before, not done: left over, one per item (R5.1)."""
        if not (left and todo):
            return []
        before = self._days(rule, first, start - timedelta(days=LEFT_DAYS), start - timedelta(days=1), last)
        if before and not self._done(ident, before[-1]):  # the latest time only: a newer one lapses an older
            item = self.conn.execute("SELECT * FROM item WHERE id = ?", (ident,)).fetchone()
            late = guessed(self.conn, item, before[-1])
            once = item["kind"] == "task"
            return [WeekItem(f"l{ident}@{before[-1].isoformat()}", "left", before[-1], None, text, expected=late,
                             weight="free" if once or _habit(rule) else "must",
                             note=ONE_TIME[1] if once else "")]  # fmt: skip
        return []

    def _note(self, row: sqlite3.Row, rule: Rule, first: date, last: date | None, start: date, *, month: bool) -> str:
        """Of a habit, what may make it worth a word after all, from fields."""
        notes = ["every week"] if not often(rule) and not month else []
        # a month's line has the day it begins
        if first >= start and not month and not self._there_before(int(row["id"]), first):
            notes.append("begins now")
        if row["todo"] or row["kind"] == "due":  # nobody marks an event done
            before = self._days(rule, first, start - timedelta(days=LEFT_DAYS), start - timedelta(days=1), last)
            missed = list(itertools.takewhile(lambda day: not self._done(int(row["id"]), day), reversed(before)))
            if len(missed) > 1:
                notes.append(f"not done the last {len(missed)} times")
        return ", ".join(notes)

    def _there_before(self, ident: int, first: date) -> bool:
        """Whether the thing had a time in the month before what is its first day now: one that a reminder of it came
        for, or was missed, or that was marked done (#1280). Then it was put off ("not this week") and does not begin.
        A habit that never had a reminder nor a mark leaves no trace of that."""
        found = self.conn.execute(
            "SELECT EXISTS (SELECT 1 FROM reminder_firing f JOIN reminder r ON r.id = f.reminder_id "
            "WHERE r.item_id = ?1 AND f.item_occurrence >= ?3 AND f.item_occurrence < ?2) "
            "OR EXISTS (SELECT 1 FROM item_done WHERE item_id = ?1 AND occurrence >= ?3 AND occurrence < ?2)",
            (ident, first.isoformat(), (first - timedelta(days=PUT_OFF_DAYS)).isoformat()),
        ).fetchone()
        return bool(found[0])

    def _ahead(self, day: date | None) -> date | None:
        """A day already past helps nobody: what was to be done on it is told without it."""
        return None if day is None or day < self._today() else day

    def _bill(self, ident: int, text: str, start: date, end: date, *, left: bool) -> list[WeekItem]:
        """A nudged bill by its open periods: those of the time, and every earlier one unpaid (R2.6: no cut)."""
        found = []
        for row in self.conn.execute(
            f"SELECT r.* FROM due_period r JOIN item i ON i.id = r.item_id WHERE r.item_id = ? AND {KEPT} "
            "AND r.due_on <= ? ORDER BY r.due_on, r.cycle",
            (ident, end.isoformat()),
        ).fetchall():
            day = date.fromisoformat(str(row["due_on"]))
            named = f"{text} ({clean(str(row['label']))})" if row["label"] else text
            guess, to_come = expected(self.conn, row), awaited(self.conn, row, self.zone)
            if day >= start and to_come:  # #1285: no debt yet, and told together with the others that are to come
                note = NOT_COME + ("; the one before is paid" if self._paid_before(row) else "")
                found.append(WeekItem(f"p{row['id']}", "due", day, None, named, expected=guess, weight="free",
                                      note=note, awaited=True))  # fmt: skip
            elif day >= start:
                found.append(WeekItem(f"p{row['id']}", "due", day, None, named, expected=guess, weight="must",
                                      say_day=None if guess else self._ahead(day)))  # fmt: skip
            elif left:
                found.append(WeekItem(f"lp{row['id']}", "left", day, None, named, expected=guess, weight="must",
                                      note="no bill of it has come" if to_come else ""))  # fmt: skip
        return found

    def _paid_before(self, period: sqlite3.Row) -> bool:
        before = self.conn.execute(
            "SELECT state FROM due_period WHERE item_id = ? AND due_on < ? ORDER BY due_on DESC, cycle DESC LIMIT 1",
            (period["item_id"], period["due_on"]),
        ).fetchone()
        return before is not None and before["state"] == "done"

    def _days(self, rule: Rule | None, first: date, start: date, end: date, last: date | None) -> list[date]:
        """The item's days in [start, end], none after its end."""
        if last is not None:
            end = min(end, last)
        if end < start:
            return []
        if rule is None or rule.kind == "once":
            return [first] if start <= first <= end else []
        after = place(start - timedelta(days=1), _NOON, self.zone)
        return [
            moment.date() for moment in occurrences(rule, first, _NOON, self.zone, after, place(end, _NOON, self.zone))
        ]

    def _done(self, item: int, day: date) -> bool:
        return (
            self.conn.execute(
                "SELECT 1 FROM item_done WHERE item_id = ? AND occurrence = ?", (item, day.isoformat())
            ).fetchone()
            is not None
        )

    def _times(self, row: sqlite3.Row) -> tuple[str, ...]:
        """A frequent item's times of day: its reminders' of the day itself (a course's, R3.2), but its own alone when
        none of them comes at it: they come ahead of it then (#1209)."""
        times = {
            str(each[0])
            for each in self.conn.execute(
                "SELECT at_time FROM reminder WHERE item_id = ? AND state = 'active' AND days_before = 0", (row["id"],)
            )
        }
        if row["at_time"] and str(row["at_time"]) not in times:
            times = {str(row["at_time"])}
        return tuple(sorted(times))

    # ---- the template ------------------------------------------------------------------------------------------------
    def _today(self) -> date:
        return self._day_of(self.clock())

    def _day_of(self, at: float) -> date:
        return datetime.fromtimestamp(at, self.zone).date()

    def template(self, items: Sequence[WeekItem], start: date, *, period: str = "week", late: bool = False) -> str:
        """Core's own text of these things, "" for none: what goes when no turn could write it. At most 40 lines and
        one message's length, cut by whole lines; `late`: a month sent after its 1st (R2.7)."""
        if not items:
            return ""
        head = "week_head" if period != "month" else "month_head_late" if late else "month_head"
        lines: list[tuple[str, int]] = [(self.locale.text(head), 0)]  # each with how many things it names
        often = [item for item in items if item.kind == "often"]
        if often:
            lines += [("", 0), *((self._line(item), 1) for item in often)]
        dated = [item for item in items if item.kind in ("event", "due") and not item.awaited]
        weekdays = [name.strip() for name in self.locale.text("week_weekdays").split(",")]
        by_day = start + timedelta(days=6) if period == "week" or start.weekday() == 0 else start - timedelta(days=1)
        rest = False  # the rest of a month, as dd.mm lines, stands apart from its head or its first week
        for day in sorted({item.day for item in dated}):
            those = [(self._line(item), 1) for item in dated if item.day == day]
            if day <= by_day:  # a week, and a month's first week when the 1st is a Monday (R2.0.6), by day
                lines += [("", 0), (f"{weekdays[day.weekday()]}, {day.strftime('%d.%m')}", 0), *those]
            else:
                if not rest:
                    lines.append(("", 0))
                    rest = True
                lines += [(f"{day.strftime('%d.%m')} · {line}", 1) for line, _ in those]
        if to_come := [item.text for item in items if item.awaited]:  # #1285
            bills = self.locale.text("summary_awaited").format(bills=", ".join(to_come))
            lines += [("", 0), (bills, len(to_come))]
        left = [item for item in items if item.kind == "left"]
        if left:
            lines += [("", 0), (self.locale.text("week_left_head"), 0)]
            lines += [(f"{self._said_day(item)} · {item.text}", 1) for item in left]
        return self._fitted(lines)

    def _said_day(self, item: WeekItem) -> str:
        day = item.day.strftime("%d.%m")
        return self.locale.text("about_day").format(day=day) if item.expected else day  # #1046

    def _fitted(self, lines: list[tuple[str, int]]) -> str:
        """The lines one message holds, never ending on a blank or a heading, then how many things are left out."""
        lines = [(line if len(line) <= LINE_CHARS else line[: LINE_CHARS - 1] + "…", named) for line, named in lines]

        def text(kept: int) -> str:
            hidden = sum(named for _, named in lines[kept:])
            more = [self.locale.text("summary_more").format(n=hidden)] if hidden else []
            return "\n".join([*(line for line, _ in lines[:kept]), *more])

        kept = min(len(lines), LINES)
        while kept > 1 and (not lines[kept - 1][1] or len(text(kept)) > TEMPLATE_CHARS):
            kept -= 1
        return _cut(text(kept))

    def _line(self, item: WeekItem) -> str:
        if item.kind == "often" and item.until is not None:  # one without an end is in no template (#1209)
            key = "summary_every_day_until" if item.daily else "summary_often_until"
            line = self.locale.text(key).format(end=item.until.strftime("%d.%m"), text=item.text)
            weekdays = [name.strip().lower() for name in self.locale.text("week_weekdays").split(",")]
            when = " ".join(part for part in (", ".join(weekdays[day] for day in item.weekdays),
                                              ", ".join(item.times)) if part)  # fmt: skip
            return f"{line} — {when}" if when else line
        text = f"{item.text} — {item.until.strftime('%d.%m')}" if item.until is not None else item.text  # a span
        if item.kind == "due":
            guess = (
                "week_expected" if item.id.startswith("p") else "week_expected_other"
            )  # a bill's period is paid (#1046)
            return self.locale.text(guess if item.expected else "week_deadline").format(text=text)
        return f"{item.time} · {text}" if item.time else text

    # ---- the person's choice -----------------------------------------------------------------------------------------
    def mode(self, person: str) -> str:
        row = self.conn.execute("SELECT mode FROM week_pref WHERE person_id = ?", (person,)).fetchone()
        if row is not None:
            return str(row["mode"])
        return "on" if self.when_empty else "skip_empty"

    def set_mode(self, person: str, mode: str) -> None:
        if mode not in MODES:
            raise ValueError(f"mode: one of {', '.join(MODES)}")
        self.conn.execute(
            "INSERT INTO week_pref(person_id, mode) VALUES (?, ?) ON CONFLICT(person_id) DO UPDATE SET mode = ?",
            (person, mode, mode),
        )
        self.events.log("week_mode_set", {"mode": mode})

    # ---- the summaries, queued ---------------------------------------------------------------------------------------
    def queue_day(self, day: str) -> int:
        """The daily job at 09:00 (R2.0.5-9): on the 1st to the 3rd, the month for each person who has none yet (a Mac
        asleep on the 1st catches up once); on a Monday that is not the 1st, the week. A Monday the 1st gets the month
        only. How many were queued."""
        today = date.fromisoformat(day)
        queued = 0
        month: set[str] = set()
        if today.day <= MONTH_LATE_DAYS:
            month = self._queue("month", today.replace(day=1))
            queued += len(month)
        if today.weekday() == 0 and today.day != 1:  # not beside a month queued late this same morning: one message
            queued += len(self._queue("week", today, besides=month))
        if queued:
            self.events.log("week_queued", {"summaries": queued})
        return queued

    def _queue(self, period: str, start: date, *, besides: Collection[str] = ()) -> set[str]:
        """Queue the period for each person who wants it and has none, but those in `besides`; who was queued."""
        end = _month_end(start) if period == "month" else start + timedelta(days=6)
        queued: set[str] = set()
        for person in self.members:
            mode = self.mode(person)
            if mode == "off" or person in besides:
                continue
            if self.conn.execute(
                "SELECT 1 FROM week_summary WHERE person_id = ? AND period = ? AND week_start = ?",
                (person, period, start.isoformat()),
            ).fetchone():
                continue
            try:  # one person's broken summary leaves the others theirs (the final review's I1)
                items = self.items(person, start, end, left=True, month=period == "month")
            except Exception as exc:
                self.events.log("week_failed", {"error": type(exc).__name__})
                continue
            empty = not any(item.kind != "open" for item in items)
            # who said so hears nothing of an empty period; for who said nothing a turn may still know of a holiday
            # (#1209). Kept as dropped: a later day of the catch-up does not queue it
            if empty and mode == "skip_empty" and self._said_mode(person):
                self.conn.execute(
                    "INSERT OR IGNORE INTO week_summary(person_id, period, week_start, items, template, state, "
                    "queued_at, ended_at, error) VALUES (?, ?, ?, '[]', '', 'dropped', ?, ?, 'empty')",
                    (person, period, start.isoformat(), self.clock(), self.clock()),
                )
                continue
            whos = _whos([item for item in items if item.weight != "around"])  # of those that are stored
            cursor = self.conn.execute(
                "INSERT OR IGNORE INTO week_summary(person_id, period, week_start, items, template, state, queued_at) "
                "VALUES (?, ?, ?, ?, ?, 'queued', ?)",
                (
                    person,
                    period,
                    start.isoformat(),
                    json.dumps(
                        [item.as_data(stored=True) for item in items if item.weight != "around"], ensure_ascii=False
                    ),
                    self.template(  # what must be told, what ends, and an errand, which only the writer can weigh
                        [
                            item if item.awaited else self._with_whose(item, whos)
                            for item in items
                            if item.weight == "must"
                            or item.awaited
                            or (
                                not item.others
                                and (
                                    item.note in ONE_TIME
                                    or (item.weight == "free" and item.until is not None and item.until <= end)
                                )
                            )
                        ],
                        start,
                        period=period,
                        late=self._today() > start,
                    ),
                    self.clock(),
                ),
            )
            if cursor.rowcount:
                queued.add(person)
        return queued

    def _said_mode(self, person: str) -> bool:
        return self.conn.execute("SELECT 1 FROM week_pref WHERE person_id = ?", (person,)).fetchone() is not None

    async def on_day(self, day: str) -> None:
        """The daily job's form of `queue_day`."""
        self.queue_day(day)

    def summary_items(self, summary: int) -> list[WeekItem]:
        row = self.conn.execute("SELECT items FROM week_summary WHERE id = ?", (summary,)).fetchone()
        return [] if row is None else [WeekItem.from_data(item) for item in json.loads(row["items"])]

    def turn_text(self, summary: int) -> str:
        """The summary turn's message: the items by id, as data, cleaned of Core's and the gateway's marks. No reminder
        and no reminder's time is in it (R2.7)."""
        row = self.conn.execute("SELECT * FROM week_summary WHERE id = ?", (summary,)).fetchone()
        if row is None:
            return ""
        start = date.fromisoformat(str(row["week_start"]))
        month = row["period"] == "month"
        last = _month_end(start) if month else start + timedelta(days=6)
        member = self.members.get(str(row["person_id"]))
        name = clean(member.name) if member is not None else "the person"
        lines = []
        items = self.summary_items(summary)
        whos = _whos(items)
        for item in items:
            parts = [item.id, item.weight, item.kind]
            if item.kind == "often":
                if item.weekdays:
                    parts.append("every week on " + ", ".join(_WEEKDAYS[day] for day in item.weekdays))
                elif item.daily or item.every:
                    parts.append("every day" if item.daily else f"every {item.every} days")
                else:
                    parts.append("repeats")  # queued by a version that kept no more (#1209)
                if item.days and month:
                    parts.append(f"{'next' if item.every or item.before else 'begins'} on {_named(item.days[0])}")
                elif item.days:
                    parts.append("this week: " + ", ".join(map(_named, item.days)))
                if item.until is not None:
                    parts.append(f"until {_named(item.until)}")
                if item.times:
                    parts.append("at " + ", ".join(item.times))
            elif item.kind != "open":
                parts.append(_named(item.day))
                if item.time:
                    parts.append(item.time)
                if item.until is not None:
                    parts.append(f"until {_named(item.until)}")
                if item.expected:
                    parts.append("usually due about that day, which no paper names: say it so")
            if item.others:
                who, several = " and ".join(whos[one] for one in item.others), len(item.others) > 1
                if item.kind in ("event", "often"):
                    parts.append(f"only {who} {'are' if several else 'is'} reminded")
                else:
                    parts.append(f"{who} {'do' if several else 'does'} this")
            parts += [item.note] if item.note else []
            parts.append(item.text)
            lines.append("- " + " | ".join(" ".join(clean(part).split()) for part in parts))
        musts, empty = sum(item.weight == "must" for item in items), ""
        if not musts and self.mode(str(row["person_id"])) == "on":
            empty = " Write also when nothing is planned: they want to hear it."
        elif not musts:
            empty = " Nothing here must be told: when nothing is worth a message, the text may be empty."
        head = (
            f"The {'month' if month else 'week'} of {name}, {start.isoformat()} to {last.isoformat()}."
            + self._month_note(row, start)
            + " Of each thing: its id, its weight, its kind, its day, more, and what it is. Kinds: event happens (at "
            "its time when one is given); due must be done or paid by its day; left is still not done from before; "
            "often repeats; open is a to-do with no day. "
            f"At most {most_chars(month, musts)} characters.{empty} Write the summary and call klepa__write_week with "
            "it and every id, in told or in left_out; then answer with the one word: done."
        )
        around = self._around(str(row["person_id"]), start, last, items, month=month)
        return head + "\n\n" + ("\n".join(lines) if lines else "(nothing)") + around

    def _around(self, person: str, start: date, end: date, listed: Sequence[WeekItem], *, month: bool) -> str:
        """The turn's second part, as things are now; its failure never loses the summary."""
        if self.around is None:
            return ""
        try:
            going_on = [
                one for one in self.items(person, start, end, left=False, month=month) if one.weight == "around"
            ]
            return "\n\nAround it:\n\n" + self.around(person, start, end, [*listed, *going_on])
        except Exception as exc:
            self.events.log("week_around_failed", {"error": type(exc).__name__})
            return ""

    def _month_note(self, row: sqlite3.Row, start: date) -> str:
        if row["period"] != "month":
            return ""
        queued = self._day_of(float(row["queued_at"]))
        return f" Sent late, on {queued.isoformat()}." if queued > start else ""

    def old(self, summary: int) -> bool:
        """Queued by a version that gave its things no weight: no text can be judged, and its own template goes."""
        return any(not item.weight for item in self.summary_items(summary))

    def write(self, summary: int, text: str, told: Sequence[str], left_out: Sequence[str]) -> None:
        """The turn's text, kept only when it says what must be told and nothing that no listed thing has (#1209). An
        empty one, where there may be nothing worth a message, ends the summary."""
        row = self.conn.execute("SELECT person_id, period, state FROM week_summary WHERE id = ?", (summary,)).fetchone()
        if row is None or row["state"] != "running":
            raise WeekRefused("the summary is written" if row is not None and row["state"] == "written" else
                              "the summary is over")  # fmt: skip
        items, text, month = self.summary_items(summary), text.strip(), row["period"] == "month"
        wrong = _wrong_ids(items, told, left_out)
        given = _whos(items).values()
        if whose_summaries.misplaced(text, given, self.locale.own_words.get("before_name", ())):
            wrong.append(
                f"text: write {', '.join(given)} exactly as it stands, as a word of its own: the one who does "
                "something, with no ending and after no preposition"
                if given
                else "text: no listed thing has a word in braces, so write none"
            )
        asked, to_come = self._asked.setdefault(summary, set()), [item.id for item in items if item.awaited]
        if to_come and NOT_COME not in asked and not any(one in told for one in to_come):  # #1285: once
            asked.add(NOT_COME)
            wrong.append(
                f"text: say in a few words that the usual bills have not come yet: {', '.join(to_come)}. If the text "
                "does say it, give their ids in told"
            )
        if text:
            wrong += self._wrong_text(summary, text, items, set(told), month)
        elif told:  # what must be told is in there, or refused already
            wrong.append("text: write it; there are things to tell")
        elif self.mode(str(row["person_id"])) == "on":
            wrong.append("text: write it; this person wants to hear it also when nothing is planned")
        if wrong:
            raise WeekRefused("; ".join(wrong))
        self._asked.pop(summary, None)
        state, kept, error = ("written", text, None) if text else ("dropped", None, "empty")
        self.conn.execute(
            "UPDATE week_summary SET state = ?, text = ?, error = ?, ended_at = ? WHERE id = ? AND state = 'running'",
            (state, kept, error, self.clock(), summary),
        )
        self.events.log("week_written" if text else "week_not_needed", {})

    def _wrong_text(
        self, summary: int, text: str, items: Sequence[WeekItem], told: Collection[str], month: bool
    ) -> list[str]:
        """What is wrong with a text. A bill's known day is asked for each time; whether the other things are there no
        rule can surely tell ("on New Year's night"), so each is asked about once."""
        wrong, musts = [], [item for item in items if item.weight == "must"]
        if len(text) > (most := most_chars(month, len(musts))):
            wrong.append(f"text: at most {most} characters, it has {len(text)}")
        times = {time for item in items for time in (item.time, *item.times, *times_in(item.text)) if time}
        if strange := strange_times(text, times):
            wrong.append("text: a time that no listed thing has: " + ", ".join(strange))
        if strange := strange_words(text, [item.text for item in items]):
            wrong.append("text: a link or a number that no listed thing has: " + ", ".join(strange))
        today, how = self._today(), "its date" if month else "its weekday or its date"
        dayless = {
            item.id for item in musts
            if item.say_day is not None and not says_day(
                text, item.say_day, month=month, today=today, alone=item.id.startswith("p")
            )
        }  # fmt: skip
        if bills := [item.id for item in musts if item.id in dayless and item.id.startswith("p")]:
            wrong.append(f"text: a bill needs its day, as {how}: " + ", ".join(bills))
        asked = self._asked.setdefault(summary, set())
        missing = [
            item.id for item in musts
            if item.id in told and item.id not in asked and item.id not in bills
            and (item.id in dayless or not has_trace(text, item.text))
        ]  # fmt: skip
        whos = _whos(items)
        if nobodys := [
            item.id for item in items
            if item.others and item.kind not in ("event", "often") and item.id in told and not item.awaited
            and f"whose {item.id}" not in asked and not any(whos[who] in text for who in item.others)
        ]:  # fmt: skip
            asked.update(f"whose {one}" for one in nobodys)
            wrong.append(
                f"text: another member does these, and the text does not say so: {', '.join(nobodys)}. Leave them out, "
                "or say who by the word in braces that their line has"
            )
        if missing:
            asked.update(missing)
            wrong.append(
                f"text: these must be told, each by name and with {how} when it has one, and were not found: "
                f"{', '.join(missing)}. If the text does say them, call once more with it as it is"
            )
        return wrong

    def send_pending(self) -> int:
        """Summaries ready to go: written ones as written, the others as Core's template; never in quiet hours, and
        never after their day (a month's: the 3rd). How many were queued."""
        now = self.clock()
        today = self._today().isoformat()
        dropped = self.conn.execute(
            "UPDATE week_summary SET state = 'dropped', ended_at = ? WHERE sent_at IS NULL "
            "AND state NOT IN ('sent', 'dropped') AND ((period = 'week' AND week_start < ?) "
            "OR (period = 'month' AND week_start < date(?, ?)))",
            (now, today, today, f"-{MONTH_LATE_DAYS - 1} days"),
        ).rowcount
        if dropped:
            self.events.log("week_dropped", {"summaries": dropped})
        if self.turns:
            self.conn.execute(
                "UPDATE week_summary SET state = 'cancelled', error = 'no turn in time', ended_at = ? "
                "WHERE state IN ('queued', 'running') AND queued_at + ? <= ?",
                (now, WEEK_TURN_SECONDS, now),
            )
        else:
            self.conn.execute(
                "UPDATE week_summary SET state = 'cancelled', error = 'no turns', ended_at = ? "
                "WHERE state IN ('queued', 'running')",  # a turn a restart cut, with no reader now (the review's I2)
                (now,),
            )
        if in_quiet_hours(datetime.fromtimestamp(now, self.zone), self.quiet, self.zone):
            return 0
        rows = self.conn.execute(
            "SELECT * FROM week_summary WHERE state IN ('written', 'failed', 'cancelled') AND sent_at IS NULL "
            "ORDER BY id"
        ).fetchall()
        count = 0
        for row in rows:
            member, written = self.members.get(str(row["person_id"])), row["state"] == "written"
            mode = "off" if member is None else self.mode(member.person_id)  # as they want it now
            text = str(row["text"]) if written else self._plain(row, mode)
            if member is None or mode == "off" or not text:
                self.conn.execute(
                    "UPDATE week_summary SET state = 'dropped', error = ?, ended_at = ? WHERE id = ?",
                    ("off" if mode == "off" else "empty", now, row["id"]),
                )
                self.events.log("week_dropped", {"summaries": 1})
                continue
            names = {
                place: str(self.conn.execute("SELECT name FROM member WHERE person_id = ?", (who,)).fetchone()[0])
                for who, place in _whos(self.summary_items(int(row["id"]))).items()
            }
            text = _cut(whose_summaries.put_in(text, names))
            with transaction(self.conn):
                count += self.outbox.enqueue_text(f"week_summary:{row['id']}", member.telegram_id, text)
                self.conn.execute("UPDATE week_summary SET state = 'sent', sent_at = ? WHERE id = ?", (now, row["id"]))
            self.events.log("week_sent", {"written": written})
        return count

    @staticmethod
    def _with_whose(item: WeekItem, whos: Mapping[str, str]) -> WeekItem:
        """For Core's own text: whose it is, for who reads only the line may take it for theirs."""
        if not item.others:
            return item
        place = f" ({', '.join(whos[who] for who in item.others)})"
        most = LINE_CHARS - PLACE_ROOM - len(place)  # the line has its day or time too, and a cut place has no name
        text = item.text if len(item.text) <= most else item.text[: most - 1] + "…"
        return replace(item, text=text + place)

    def _plain(self, row: sqlite3.Row, mode: str) -> str:
        """What goes when no text came: Core's template; when nothing must be told, only for who wants to hear it all
        the same, and then at least that nothing is planned (#1209)."""
        summary, template = int(row["id"]), _cut(str(row["template"]))
        if self.old(summary) or any(
            item.weight == "must" or item.awaited or (item.note in ONE_TIME and not item.others)
            for item in self.summary_items(summary)
        ):
            return template
        if mode != "on":
            return ""
        return template or self.locale.text("month_empty" if row["period"] == "month" else "week_empty")

    async def run(self, stop: asyncio.Event) -> None:
        """Sends what is ready, also while no reader runs and after quiet hours."""
        while not stop.is_set():
            self.send_pending()
            await sleep_or_stop(stop, TICK_SECONDS)


def _wrong_ids(items: Sequence[WeekItem], told: Sequence[str], left_out: Sequence[str]) -> list[str]:
    listed, given = {item.id for item in items}, [*told, *left_out]
    wrong = []
    if set(given) != listed or len(given) != len(listed):
        off = sorted(listed.symmetric_difference(given)) or sorted({one for one in given if given.count(one) > 1})
        wrong.append("told and left_out: every listed id in one of them, once, and no other: " + ", ".join(off))
    if lost := [item.id for item in items if item.weight == "must" and item.id in left_out]:
        wrong.append("these must be told, never left out: " + ", ".join(lost))
    return wrong


def _named(day: date) -> str:
    return f"{day.strftime('%A')} {day.isoformat()}"


def _month_end(day: date) -> date:
    following = (day.replace(day=28) + timedelta(days=4)).replace(day=1)
    return following - timedelta(days=1)


def _cut(text: str) -> str:
    return text if len(text) <= TEMPLATE_CHARS else text[: TEMPLATE_CHARS - 1] + "…"
