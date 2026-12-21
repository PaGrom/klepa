"""Stage 4b part 3: what's on this week (design 2026-12-06-klepa-stage4b-this-week-design.md).

Every Monday at 09:00 each person gets their week: the reminders that fire for them, the deadlines in the documents
they can see, and what is still not marked done from the week before. Core collects the items and renders its own
template; a background turn of the person's reader retells them in Klepa's words with `write_week`, and Core sends
that text only when it holds exactly the items it was given. Otherwise, or when no turn could run, the template goes.
Each person turns the summary on, off, or off for empty weeks by a message to Klepa.
"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from datetime import time as time_of_day
from zoneinfo import ZoneInfo

from .aio import sleep_or_stop
from .config import Member
from .db import transaction
from .events import EventLog
from .gatekeeper.outbox import Outbox
from .host.served import clean
from .knowledge import ASKED_REMINDER_KINDS
from .locale import Locale
from .matters import FIRING_OPEN
from .recurrence import Rule, in_quiet_hours, occurrence_for, occurrences, place
from .reminders import item_end

MODES = ("on", "off", "skip_empty")
WEEK_AT = time_of_day(9)  # the owner, 2026-12-06: "on Monday morning"
WEEK_TURN_SECONDS = 600.0  # the model's one chance to write it; then Core's template goes
TEXT_CHARS = 3500  # inside Telegram's 4096 for one message
TEMPLATE_CHARS = 4000
TICK_SECONDS = 30.0
_ISO = "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]"
APPOINTMENT_WORDS = ("appointment", "visit", "meeting", "consultation")  # the extractor's English field kinds
_TIME = re.compile(r"(?<![\d:])([01]?\d|2[0-3]):([0-5]\d)(?![\d:])")


class WeekRefused(Exception):
    """A written week Core does not send, and why, for the turn's model."""


@dataclass(frozen=True)
class WeekItem:
    id: str  # r<reminder>@<day>, d<fact key> or l<firing>
    kind: str  # reminder, deadline or left
    day: date
    time: str | None  # HH:MM
    text: str
    others: tuple[str, ...]  # the other people a reminder goes to
    record: str | None  # a deadline's record: the person's name for it, else its file name
    ahead: int = 0  # a repeat's reminder that many days before its day (#265)

    def as_data(self) -> dict[str, object]:
        return {
            "id": self.id,
            "kind": self.kind,
            "day": self.day.isoformat(),
            "time": self.time,
            "text": self.text,
            "with": list(self.others),
            "record": self.record,
            "ahead": self.ahead,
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
            int(str(data.get("ahead", 0))),
        )


def _is_appointment(kind: str) -> bool:
    return any(word in kind.lower() for word in APPOINTMENT_WORDS)


def _appointment_time(row: sqlite3.Row) -> str | None:
    """An appointment's time from its record line; a due date's "by 23:59" or a printed time is no meeting (#254)."""
    if not _is_appointment(str(row["field_kind"])):
        return None
    return _time_in(str(row["quote"] or "")) or _time_in(str(row["statement"]))


def _time_in(text: str) -> str | None:
    """The one time of day a record's line names (an appointment's "16.12.2026, 14:00"); none when it names none or
    several (opening hours)."""
    found = {f"{int(hour):02d}:{minute}" for hour, minute in _TIME.findall(text)}
    return found.pop() if len(found) == 1 else None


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
        self.turns = False  # a reader runs background turns: else the template goes at once

    # ---- the items ---------------------------------------------------------------------------------------------------
    @staticmethod
    def monday_start(day: date) -> date:
        return day - timedelta(days=day.weekday())

    def items(self, person: str, start: date, end: date, *, left: bool) -> list[WeekItem]:
        """The person's items from `start` to `end`, both whole days: by day, then time."""
        found = self._said_once(person, self._reminders(person, start, end), self._deadlines(person, start, end))
        if left:
            found += self._left(person, start)
        return sorted(found, key=lambda item: (item.kind == "left", item.day, item.time or "99:99", item.id))

    def _said_once(self, person: str, reminders: list[WeekItem], deadlines: list[WeekItem]) -> list[WeekItem]:
        """A once-only reminder set from a date the week tells (a deadline as `_deadlines` shows it) is not told on
        or before that date: the date is, on its own day and in its own week (the owner, 2026-12-07: one thing, one
        line; 2026-12-14: what happens and when, not when a reminder goes off). Any other reminder stays (#254)."""
        told = self._told_dates(person)
        kept = []
        for item in reminders:
            date_of = told.get(int(item.id[1:].split("@")[0]))
            if date_of is None or item.day > date_of[0]:
                kept.append(item)
        return kept + deadlines

    def _told_dates(self, person: str) -> dict[int, tuple[date, str]]:
        """Once-only reminder -> the date, and its kind, of the fact it was set from, when a week would tell it."""
        rows = self.conn.execute(
            "SELECT r.id, f.field_value, f.field_kind FROM reminder r JOIN item i ON i.id = r.item_id "
            "JOIN fact f ON f.key = i.fact_key "
            "WHERE json_extract(r.rule, '$.kind') = 'once' AND f.space_id IN ('shared', ?) "
            "AND f.superseded_by IS NULL AND f.status != 'hidden' AND f.conflict_with IS NULL "
            "AND f.field_kind LIKE 'date%' AND f.field_kind NOT LIKE ? AND f.field_value GLOB ?",
            (f"personal:{person}", ASKED_REMINDER_KINDS, _ISO),
        ).fetchall()
        told: dict[int, tuple[date, str]] = {}
        for row in rows:
            try:
                told[int(row["id"])] = (date.fromisoformat(str(row["field_value"])), str(row["field_kind"]))
            except ValueError:  # no calendar's date: no deadline either
                continue
        return told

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
            begin = date.fromisoformat(row["start_date"])
            # a repeat with a lead is told under its day, not under its reminder's (#265; the owner, 2026-12-14)
            lead = int(row["days_before"]) if rule.kind != "once" else 0
            shift = timedelta(days=lead)

            def day_of(moment: datetime, rule: Rule = rule, begin: date = begin, lead: int = lead) -> date:
                local = moment.astimezone(self.zone).date()
                return occurrence_for(rule, begin, lead, local) if lead else local

            moments = [
                moment
                for moment in occurrences(rule, begin, at, self.zone, after - shift, until - shift, lead)
                if moment.timestamp() > float(row["created_at"])  # a time passed when it was set never comes
            ]
            last = item_end(self.conn, row["item_id"])  # a course's end: none of its days after it (#586)
            if last is not None:
                moments = [moment for moment in moments if day_of(moment) <= last]
            if row["first_at"] is not None:  # a repeat's first time today ("today" means today, 2026-12-11)
                first = datetime.fromtimestamp(float(row["first_at"]), UTC).astimezone(self.zone)
                # its day is its own: the rule's passed time there never comes, even when a move kept created_at
                moments = [moment for moment in moments if day_of(moment) != day_of(first)]
                if start <= day_of(first) <= end:
                    moments = sorted([first, *moments])
            for moment in moments:
                day = day_of(moment)
                found.append(
                    WeekItem(
                        f"r{row['id']}@{day.isoformat()}",
                        "reminder",
                        day,
                        None if lead else moment.astimezone(self.zone).strftime("%H:%M"),
                        clean(str(row["text"])),
                        self._others(person, recipients),
                        None,
                        lead,
                    )
                )
        return found

    def _deadlines(self, person: str, start: date, end: date) -> list[WeekItem]:
        rows = self.conn.execute(
            "SELECT f.key, f.field_value, f.field_kind, f.statement, f.quote, f.source_evidence_id, e.label, "
            "e.original_name "
            "FROM fact f LEFT JOIN evidence e ON e.id = f.source_evidence_id "
            "WHERE f.space_id IN ('shared', ?) AND f.superseded_by IS NULL AND f.status != 'hidden' "
            "AND f.conflict_with IS NULL AND f.field_kind LIKE 'date%' AND f.field_kind NOT LIKE ? "
            "AND f.field_value GLOB ? AND f.field_value >= ? AND f.field_value <= ? ORDER BY f.field_value, f.id",
            (f"personal:{person}", ASKED_REMINDER_KINDS, _ISO, start.isoformat(), end.isoformat()),
        ).fetchall()
        found = []
        seen: set[tuple[str, str]] = set()  # one record's day, read twice (two wordings of one line), is said once
        for row in rows:
            if row["source_evidence_id"] is not None:
                same = (str(row["source_evidence_id"]), str(row["field_value"]))
                if same in seen:
                    continue
                seen.add(same)
            try:
                day = date.fromisoformat(str(row["field_value"]))
            except ValueError:  # a date no calendar has (an OCR slip): no deadline (the final review's I1)
                continue
            found.append(
                WeekItem(
                    f"d{row['key']}",
                    "deadline",
                    day,
                    _appointment_time(row),
                    clean(str(row["statement"])),
                    (),
                    _named(row["label"] or row["original_name"]),
                )
            )
        return found

    def _left(self, person: str, start: date) -> list[WeekItem]:
        """Firings of the week before `start` that wait to be marked done."""
        begin = place(start - timedelta(days=7), time_of_day(0), self.zone).timestamp()
        end = place(start, time_of_day(0), self.zone).timestamp()
        rows = self.conn.execute(
            "SELECT f.id, f.reminder_id, f.due_at, r.text, r.recipients FROM reminder_firing f "
            "JOIN reminder r ON r.id = f.reminder_id "
            f"WHERE f.state = 'sent' AND {FIRING_OPEN} AND r.until_done = 1 AND r.state != 'cancelled' "
            "AND f.due_at >= ? AND f.due_at < ? ORDER BY f.due_at, f.id",
            (begin, end),
        ).fetchall()
        told = self._told_dates(person)
        found = []
        for row in rows:
            recipients = json.loads(row["recipients"])
            if person not in recipients:
                continue
            local = datetime.fromtimestamp(float(row["due_at"]), self.zone)
            about = told.get(int(row["reminder_id"]))
            if about is not None and _is_appointment(about[1]):
                continue  # a reminder of a visit: it is over, or told on its day; nothing waits (#254 I4)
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
        if item.kind == "deadline" and item.time:  # an appointment: its time, not "due"
            return f"{item.time} · " + self.locale.text("week_event").format(record=item.record or item.text)
        if item.kind == "deadline":
            return self.locale.text("week_deadline").format(record=item.record or item.text)
        line = f"{item.time} · {item.text}" if item.time else item.text
        if item.others:
            line += " (" + self.locale.text("week_with").format(names=", ".join(item.others)) + ")"
        if item.ahead:
            line += " (" + self.locale.text("week_ahead").format(days=item.ahead) + ")"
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

    # ---- the Monday summary ------------------------------------------------------------------------------------------
    def queue_monday(self, day: str) -> int:
        """The daily job at 09:00: on a Monday, a summary for each person who wants one. How many were queued."""
        monday = date.fromisoformat(day)
        if monday.weekday() != 0:
            return 0
        queued = 0
        for person in self.members:
            mode = self.mode(person)
            if mode == "off":
                continue
            try:  # one person's broken week leaves the others theirs (the final review's I1)
                items = self.items(person, monday, monday + timedelta(days=6), left=True)
            except Exception as exc:
                self.events.log("week_failed", {"error": type(exc).__name__})
                continue
            if not items and mode == "skip_empty":
                continue
            cursor = self.conn.execute(
                "INSERT OR IGNORE INTO week_summary(person_id, period, week_start, items, template, state, queued_at) "
                "VALUES (?, 'week', ?, ?, ?, 'queued', ?)",
                (
                    person,
                    monday.isoformat(),
                    json.dumps([item.as_data() for item in items], ensure_ascii=False),
                    self.template(person, items, monday),
                    self.clock(),
                ),
            )
            queued += cursor.rowcount
        if queued:
            self.events.log("week_queued", {"summaries": queued})
        return queued

    async def on_monday(self, day: str) -> None:
        """The daily job's form of `queue_monday`."""
        self.queue_monday(day)

    def summary_items(self, summary: int) -> list[WeekItem]:
        row = self.conn.execute("SELECT items FROM week_summary WHERE id = ?", (summary,)).fetchone()
        return [] if row is None else [WeekItem.from_data(item) for item in json.loads(row["items"])]

    def turn_text(self, summary: int) -> str:
        """The week turn's message: the items by id, as data, cleaned of Core's and the gateway's marks."""
        row = self.conn.execute("SELECT * FROM week_summary WHERE id = ?", (summary,)).fetchone()
        if row is None:
            return ""
        start = date.fromisoformat(str(row["week_start"]))
        member = self.members.get(str(row["person_id"]))
        name = clean(member.name) if member is not None else "the person"
        lines = []
        for item in self.summary_items(summary):
            parts = [item.id, item.kind, f"{item.day.isoformat()} {item.day.strftime('%A')}"]
            if item.time:
                parts.append(item.time)
            parts.append(item.text)
            if item.others:
                parts.append("with: " + ", ".join(item.others))
            if item.record:
                parts.append("record: " + item.record)
            if item.ahead:
                parts.append(f"reminder {item.ahead} days before")
            lines.append("- " + " | ".join(" ".join(clean(part).split()) for part in parts))
        head = (
            f"The week of {name}, {start.isoformat()} to {(start + timedelta(days=6)).isoformat()}. Items of kind left "
            "fired last week and are still not marked done. Items may be the same thing (one bill photographed twice, "
            "a reminder and the date it is about): say each thing once, on its day. Tell what happens and when, never "
            "when a reminder about it goes off; a deadline with a time is an appointment at that time. Leave out an "
            "item that only says a reminder is set. Write the summary and call klepa__write_week with it and "
            "every id, then answer with the one word: done."
        )
        return head + "\n\n" + ("\n".join(lines) if lines else "(nothing this week)")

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
        never after their Monday. How many were queued."""
        now = self.clock()
        today = datetime.fromtimestamp(now, self.zone).date().isoformat()
        dropped = self.conn.execute(
            "UPDATE week_summary SET state = 'dropped', ended_at = ? WHERE week_start < ? AND sent_at IS NULL "
            "AND state NOT IN ('sent', 'dropped')",
            (now, today),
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


def _cut(text: str) -> str:
    return text if len(text) <= TEMPLATE_CHARS else text[: TEMPLATE_CHARS - 1] + "…"
