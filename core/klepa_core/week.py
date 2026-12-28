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
import json
import re
import sqlite3
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from datetime import time as time_of_day
from zoneinfo import ZoneInfo

from . import matters
from .aio import sleep_or_stop
from .config import Member
from .db import transaction
from .events import EventLog
from .gatekeeper.outbox import Outbox
from .host.served import clean
from .locale import Locale
from .nudges import KEPT
from .periods import expected, guessed
from .recurrence import OFTEN_DAYS, Rule, in_quiet_hours, occurrences, often, place
from .set_before import Unsaid

MODES = ("on", "off", "skip_empty")
WEEK_AT = time_of_day(9)  # the owner, 2026-12-06: "on Monday morning"
WEEK_TURN_SECONDS = 600.0  # the model's one chance to write it; then Core's template goes
TEXT_CHARS = 3500  # inside Telegram's 4096 for one message
TEMPLATE_CHARS = 4000
TICK_SECONDS = 30.0
MONTH_LATE_DAYS = 3  # a month missed on the 1st is still sent up to the 3rd (R2.0.9)
LINES = 40  # a summary's template, cut by whole lines (R2.7)
LINE_CHARS = 600  # one thing's own line: a longer one would leave no room for the others
FEW_DAYS = 3  # asked what is on this week, a repeat on no more days of it stands on each of them (the owner, #1209)
LEFT_DAYS = 14  # a to-do not done is left over this long (§5.3; a bill's unpaid periods have no cut, R2.6)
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
        )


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


def _made(item_id: str) -> int:
    """The number in an item's id: those of one moment stand in the order they were made."""
    found = re.search(r"\d+", item_id)
    return int(found[0]) if found else 0


_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_ORDER = {"often": 0, "event": 1, "due": 1, "left": 2, "open": 3}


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
        self.turns = False  # a reader runs background turns: else the template goes at once

    # ---- the items ---------------------------------------------------------------------------------------------------
    @staticmethod
    def monday_start(day: date) -> date:
        return day - timedelta(days=day.weekday())

    def items(
        self, person: str, start: date, end: date, *, left: bool, month: bool = False, by_day: bool = False
    ) -> list[WeekItem]:
        """What awaits the person from `start` to `end`, both whole days, from the items they see (bills PR 3): never a
        reminder, never a fact. A frequent item first, then by day and time, then what is left over, then the open
        to-dos. In a month a weekly item is frequent too (#608). `by_day`: in a week, one of
        `FEW_DAYS` at most stands on each of them instead (#1209)."""
        found: list[WeekItem] = []
        unsaid = Unsaid(self.conn, person, self.clock())  # #1153
        for row in self.conn.execute(
            "SELECT i.* FROM item i WHERE i.state = 'open' AND i.in_summary = 1 AND (i.matter_id IS NULL OR EXISTS "
            "(SELECT 1 FROM matter m WHERE m.id = i.matter_id AND m.state = 'open')) ORDER BY i.id"
        ).fetchall():
            if not matters.item_visible(self.conn, person, row):
                continue
            try:  # one broken item leaves the rest of the summary (the final review's M2)
                found += self._of_item(
                    row,
                    unsaid.item(row) or self.locale.text("plan_no_words"),
                    start,
                    end,
                    left=left,
                    month=month,
                    by_day=by_day,
                )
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
        if kind == "task" or (row["todo"] and first is None):
            return [] if last is not None and last < start else [
                WeekItem(f"o{ident}", "open", start, None, text, weight="free")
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
                              weight="free")] if days else []  # fmt: skip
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
        found = [
            WeekItem(
                f"{'e' if event else 'd'}{ident}@{day.isoformat()}",
                "event" if event else "due",
                day,
                at,
                text,
                expected=(guess := guessed(self.conn, row, day)),
                weight="free" if habit else "must",
                say_day=None if habit or guess else self._ahead(day),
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
            return [WeekItem(f"l{ident}@{before[-1].isoformat()}", "left", before[-1], None, text, expected=late,
                             weight="free" if _habit(rule) else "must")]  # fmt: skip
        return []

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
            guess = expected(self.conn, row)
            if day >= start:
                found.append(WeekItem(f"p{row['id']}", "due", day, None, named, expected=guess, weight="must",
                                      say_day=None if guess else self._ahead(day)))  # fmt: skip
            elif left:
                found.append(WeekItem(f"lp{row['id']}", "left", day, None, named, expected=guess, weight="must"))
        return found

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
        return datetime.fromtimestamp(self.clock(), self.zone).date()

    def template(
        self, person: str, items: Sequence[WeekItem], start: date, *, period: str = "week", late: bool = False
    ) -> str:
        """Core's own text: what goes when no turn could write it. At most 40 lines and one message's length, cut by
        whole lines; `late`: a month sent after its 1st (R2.7)."""
        if not items:
            return self.locale.text("month_empty" if period == "month" else "week_empty")
        head = "week_head" if period != "month" else "month_head_late" if late else "month_head"
        lines: list[tuple[str, int]] = [(self.locale.text(head), 0)]  # each with how many things it names
        often = [item for item in items if item.kind == "often"]
        if often:
            lines += [("", 0), *((self._line(item), 1) for item in often)]
        dated = [item for item in items if item.kind in ("event", "due")]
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
        left = [item for item in items if item.kind == "left"]
        if left:
            lines += [("", 0), (self.locale.text("week_left_head"), 0)]
            lines += [(f"{self._said_day(item)} · {item.text}", 1) for item in left]
        opened = [item.text for item in items if item.kind == "open"]
        if opened:
            lines += [("", 0), (self.locale.text("summary_open").format(items=", ".join(opened)), len(opened))]
        return self._fitted(lines)

    def _said_day(self, item: WeekItem) -> str:
        day = item.day.strftime("%d.%m")
        return self.locale.text("about_day").format(day=day) if item.expected else day  # #1046

    def _fitted(self, lines: list[tuple[str, int]]) -> str:
        """The lines one message holds, never ending on a blank or a heading, then how many things are left out."""
        lines = [  # the open to-dos' one line goes whole or not at all: what it names is counted
            (line if len(line) <= LINE_CHARS or named > 1 else line[: LINE_CHARS - 1] + "…", named)
            for line, named in lines
        ]

        def text(kept: int) -> str:
            hidden = sum(named for _, named in lines[kept:])
            more = [self.locale.text("summary_more").format(n=hidden)] if hidden else []
            return "\n".join([*(line for line, _ in lines[:kept]), *more])

        kept = min(len(lines), LINES)
        while kept > 1 and (not lines[kept - 1][1] or len(text(kept)) > TEMPLATE_CHARS):
            kept -= 1
        return _cut(text(kept))

    def _line(self, item: WeekItem) -> str:
        if item.kind == "often":
            if item.until is not None:
                key = "summary_every_day_until" if item.daily else "summary_often_until"
                line = self.locale.text(key).format(end=item.until.strftime("%d.%m"), text=item.text)
            else:
                line = self.locale.text("summary_every_day" if item.daily else "summary_often").format(text=item.text)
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
            if empty and mode == "skip_empty":  # kept as dropped: a later day of the catch-up does not queue it
                self.conn.execute(
                    "INSERT OR IGNORE INTO week_summary(person_id, period, week_start, items, template, state, "
                    "queued_at, ended_at, error) VALUES (?, ?, ?, '[]', '', 'dropped', ?, ?, 'empty')",
                    (person, period, start.isoformat(), self.clock(), self.clock()),
                )
                continue
            cursor = self.conn.execute(
                "INSERT OR IGNORE INTO week_summary(person_id, period, week_start, items, template, state, queued_at) "
                "VALUES (?, ?, ?, ?, ?, 'queued', ?)",
                (
                    person,
                    period,
                    start.isoformat(),
                    json.dumps([item.as_data() for item in items], ensure_ascii=False),
                    self.template(person, items, start, period=period, late=self._today() > start),
                    self.clock(),
                ),
            )
            if cursor.rowcount:
                queued.add(person)
        return queued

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
        for item in self.summary_items(summary):
            parts = [item.id, item.kind]
            if item.kind == "often":
                if item.weekdays:
                    parts.append("every week on " + ", ".join(_WEEKDAYS[day] for day in item.weekdays))
                elif item.daily or item.every:
                    parts.append("every day" if item.daily else f"every {item.every} days")
                else:
                    parts.append("repeats")  # queued by a version that kept no more (#1209)
                if item.days and month:
                    parts.append(f"{'next' if item.every else 'begins'} on {_named(item.days[0])}")
                elif item.days:
                    parts.append("this week: " + ", ".join(map(_named, item.days)))
                if item.until is not None:
                    parts.append(f"until {item.until.isoformat()}")
                if item.times:
                    parts.append("at " + ", ".join(item.times))
            elif item.kind != "open":
                parts.append(f"{item.day.isoformat()} {item.day.strftime('%A')}")
                if item.time:
                    parts.append(item.time)
                if item.until is not None:
                    parts.append(f"until {item.until.isoformat()}")
                if item.expected:
                    parts.append("usually due about that day, which no paper names: say it so")
            parts.append(item.text)
            lines.append("- " + " | ".join(" ".join(clean(part).split()) for part in parts))
        head = (
            f"The {'month' if month else 'week'} of {name}, {start.isoformat()} to {last.isoformat()}."
            + self._month_note(row, start)
            + " Kinds: event happens (at its time when one is given); due must be done or paid by its day; left is "
            "still not done from before; often repeats: say it once, at the top, with how often it comes, every day "
            "named for it, its times and its end; open is a to-do with no day: all of them in one closing line. Say "
            "each thing once; keep who and what each line is about. Write the summary and call klepa__write_week with "
            "it and every id, then answer with the one word: done."
        )
        return head + "\n\n" + ("\n".join(lines) if lines else "(nothing)")

    def _month_note(self, row: sqlite3.Row, start: date) -> str:
        if row["period"] != "month":
            return ""
        note = ""
        if start.weekday() == 0:
            note += " The 1st is a Monday: the first week by day, then the rest of the month."
        queued = datetime.fromtimestamp(float(row["queued_at"]), self.zone).date()
        if queued > start:
            note += f" Sent late, on {queued.isoformat()}."
        return note

    def write(self, summary: int, text: str, ids: Sequence[str]) -> None:
        """The turn's text, kept only when it holds exactly the listed items."""
        row = self.conn.execute("SELECT state FROM week_summary WHERE id = ?", (summary,)).fetchone()
        if row is None or row["state"] != "running":
            raise WeekRefused("the summary is written" if row is not None and row["state"] == "written" else
                              "the summary is over")  # fmt: skip
        listed = {item.id for item in self.summary_items(summary)}
        if set(ids) != listed or len(ids) != len(listed):
            raise WeekRefused("ids: every listed id, each once, and no other")
        text = text.strip()
        if not text or len(text) > TEXT_CHARS:
            raise WeekRefused(f"text: the summary, at most {TEXT_CHARS} characters")
        self.conn.execute(
            "UPDATE week_summary SET state = 'written', text = ?, ended_at = ? WHERE id = ? AND state = 'running'",
            (text, self.clock(), summary),
        )
        self.events.log("week_written", {})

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
            member = self.members.get(str(row["person_id"]))
            written = row["state"] == "written"
            text = str(row["text"]) if written else _cut(str(row["template"]))
            with transaction(self.conn):
                if member is not None:
                    count += self.outbox.enqueue_text(f"week_summary:{row['id']}", member.telegram_id, text)
                self.conn.execute("UPDATE week_summary SET state = 'sent', sent_at = ? WHERE id = ?", (now, row["id"]))
            self.events.log("week_sent", {"written": written})
        return count

    async def run(self, stop: asyncio.Event) -> None:
        """Sends what is ready, also while no reader runs and after quiet hours."""
        while not stop.is_set():
            self.send_pending()
            await sleep_or_stop(stop, TICK_SECONDS)


def _named(day: date) -> str:
    return f"{day.strftime('%A')} {day.isoformat()}"


def _month_end(day: date) -> date:
    following = (day.replace(day=28) + timedelta(days=4)).replace(day=1)
    return following - timedelta(days=1)


def _cut(text: str) -> str:
    return text if len(text) <= TEMPLATE_CHARS else text[: TEMPLATE_CHARS - 1] + "…"
