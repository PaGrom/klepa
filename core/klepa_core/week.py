"""Stage 4b part 3: what's on this week (design 2026-12-06-klepa-stage4b-this-week-design.md).

Every Monday at 09:00 each person gets their week: the reminders that fire for them, the deadlines in the documents
they can see, and what is still not marked done from the week before. Core collects the items and renders its own
template; a background turn of the person's reader retells them in Klepa's words with `write_week`, and Core sends
that text only when it holds exactly the items it was given. Otherwise, or when no turn could run, the template goes.
Each person turns the summary on, off, or off for empty weeks by a message to Klepa.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from datetime import time as time_of_day
from zoneinfo import ZoneInfo

from .config import Member
from .events import EventLog
from .gatekeeper.outbox import Outbox
from .host.served import clean
from .locale import Locale
from .recurrence import Rule, occurrences, place

MODES = ("on", "off", "skip_empty")
_ISO = "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]"


@dataclass(frozen=True)
class WeekItem:
    id: str  # r<reminder>@<day>, d<fact key> or l<firing>
    kind: str  # reminder, deadline or left
    day: date
    time: str | None  # HH:MM
    text: str
    others: tuple[str, ...]  # the other people a reminder goes to
    record: str | None  # a deadline's record: the person's name for it, else its file name

    def as_data(self) -> dict[str, object]:
        return {
            "id": self.id,
            "kind": self.kind,
            "day": self.day.isoformat(),
            "time": self.time,
            "text": self.text,
            "with": list(self.others),
            "record": self.record,
        }

    @staticmethod
    def from_data(data: Mapping[str, object]) -> WeekItem:
        return WeekItem(
            str(data["id"]),
            str(data["kind"]),
            date.fromisoformat(str(data["day"])),
            None if data.get("time") is None else str(data["time"]),
            str(data["text"]),
            tuple(str(name) for name in _names(data.get("with"))),
            None if data.get("record") is None else str(data["record"]),
        )


def _named(name: object) -> str | None:
    return None if not name else clean(str(name))


def _names(value: object) -> list[object]:
    return list(value) if isinstance(value, list) else []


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

    # ---- the items ---------------------------------------------------------------------------------------------------
    @staticmethod
    def monday_start(day: date) -> date:
        return day - timedelta(days=day.weekday())

    def items(self, person: str, start: date, end: date, *, left: bool) -> list[WeekItem]:
        """The person's items from `start` to `end`, both whole days: by day, then time."""
        found = self._reminders(person, start, end) + self._deadlines(person, start, end)
        if left:
            found += self._left(person, start)
        return sorted(found, key=lambda item: (item.kind == "left", item.day, item.time or "99:99", item.id))

    def _reminders(self, person: str, start: date, end: date) -> list[WeekItem]:
        after = place(start, time_of_day(0), self.zone) - timedelta(microseconds=1)
        until = place(end + timedelta(days=1), time_of_day(0), self.zone) - timedelta(microseconds=1)
        found = []
        for row in self.conn.execute(
            "SELECT * FROM reminder WHERE state IN ('active', 'done') ORDER BY id"  # done: a once-only that fired
        ).fetchall():
            recipients = json.loads(row["recipients"])
            if person not in recipients:
                continue
            rule = Rule.from_json(row["rule"])
            at = time_of_day.fromisoformat(row["at_time"])
            for moment in occurrences(rule, date.fromisoformat(row["start_date"]), at, self.zone, after, until):
                local = moment.astimezone(self.zone)
                found.append(
                    WeekItem(
                        f"r{row['id']}@{local.date().isoformat()}",
                        "reminder",
                        local.date(),
                        local.strftime("%H:%M"),
                        clean(str(row["text"])),
                        self._others(person, recipients),
                        None,
                    )
                )
        return found

    def _deadlines(self, person: str, start: date, end: date) -> list[WeekItem]:
        rows = self.conn.execute(
            "SELECT f.key, f.field_value, f.statement, e.label, e.original_name FROM fact f "
            "LEFT JOIN evidence e ON e.id = f.source_evidence_id "
            "WHERE f.space_id IN ('shared', ?) AND f.superseded_by IS NULL AND f.status != 'hidden' "
            "AND f.conflict_with IS NULL AND f.field_kind LIKE 'date%' AND f.field_value GLOB ? "
            "AND f.field_value >= ? AND f.field_value <= ? ORDER BY f.field_value, f.id",
            (f"personal:{person}", _ISO, start.isoformat(), end.isoformat()),
        ).fetchall()
        return [
            WeekItem(
                f"d{row['key']}",
                "deadline",
                date.fromisoformat(str(row["field_value"])),
                None,
                clean(str(row["statement"])),
                (),
                _named(row["label"] or row["original_name"]),
            )
            for row in rows
        ]

    def _left(self, person: str, start: date) -> list[WeekItem]:
        """Firings of the week before `start` that wait to be marked done."""
        begin = place(start - timedelta(days=7), time_of_day(0), self.zone).timestamp()
        end = place(start, time_of_day(0), self.zone).timestamp()
        rows = self.conn.execute(
            "SELECT f.id, f.due_at, r.text, r.recipients FROM reminder_firing f "
            "JOIN reminder r ON r.id = f.reminder_id "
            "WHERE f.state = 'sent' AND f.done_at IS NULL AND r.until_done = 1 AND r.state != 'cancelled' "
            "AND f.due_at >= ? AND f.due_at < ? ORDER BY f.due_at, f.id",
            (begin, end),
        ).fetchall()
        found = []
        for row in rows:
            recipients = json.loads(row["recipients"])
            if person not in recipients:
                continue
            local = datetime.fromtimestamp(float(row["due_at"]), self.zone)
            found.append(
                WeekItem(
                    f"l{row['id']}",
                    "left",
                    local.date(),
                    local.strftime("%H:%M"),
                    clean(str(row["text"])),
                    self._others(person, recipients),
                    None,
                )
            )
        return found

    def _others(self, person: str, recipients: Sequence[str]) -> tuple[str, ...]:
        return tuple(self.members[p].name for p in recipients if p != person and p in self.members)

    # ---- the template ------------------------------------------------------------------------------------------------
    def template(self, person: str, items: Sequence[WeekItem], start: date) -> str:
        """Core's own text of the week: what goes when no turn could write it."""
        if not items:
            return self.locale.text("week_empty")
        weekdays = [name.strip() for name in self.locale.text("week_weekdays").split(",")]
        lines = [self.locale.text("week_head")]
        days = sorted({item.day for item in items if item.kind != "left"})
        for day in days:
            lines += ["", f"{weekdays[day.weekday()]}, {day.strftime('%d.%m')}"]
            lines += [self._line(item) for item in items if item.kind != "left" and item.day == day]
        left = [item for item in items if item.kind == "left"]
        if left:
            lines += ["", self.locale.text("week_left_head")]
            lines += [f"{item.day.strftime('%d.%m')} · {self._line(item)}" for item in left]
        return "\n".join(lines)

    def _line(self, item: WeekItem) -> str:
        if item.kind == "deadline":
            return self.locale.text("week_deadline").format(record=item.record or item.text)
        line = f"{item.time} · {item.text}" if item.time else item.text
        if item.others:
            line += " (" + self.locale.text("week_with").format(names=", ".join(item.others)) + ")"
        return line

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
