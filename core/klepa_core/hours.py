"""The hours of one day of a thing that comes more often than once a week (#964).

A pill of 08:00 and 20:00 is one item with two reminders. "Done" at 08:05 closes the hours that have come, and the
evening one still comes; `item_done`, the mark of a whole day, is written once no hour of the day is open. A part is
marked in `hour_done`, by the reminder and the item's day. What comes once a week or less often, a bill, and what
happens once have no hours here: their day is done as a whole."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from .recurrence import Rule, occurrence_for, occurrences, often, place


@dataclass(frozen=True)
class Hour:
    reminder: int
    at: str  # HH:MM
    moment: float
    people: frozenset[str]
    come: bool  # sent, or held by the quiet hours past its moment
    closed: bool
    gone: bool  # taken off since it came: "done" may be about it, and nothing waits for it


def by_the_hour(item: sqlite3.Row) -> bool:
    return item["rule"] is not None and not item["nudge"] and often(Rule.from_json(str(item["rule"])))


def of_day(conn: sqlite3.Connection, zone: ZoneInfo, item: sqlite3.Row, day: date, now: float) -> list[Hour]:
    """Its hours of that day, in order: each reminder of the day itself that came for it, was marked, or comes yet. One
    added after its time asks for nothing that day; one taken off counts only if it came. None when fewer than two of
    them repeat: one that comes once beside a daily one ("now, and every hour until it is done") is about the same
    thing, not a second time to do it."""
    if not by_the_hour(item):
        return []
    found, repeat = [], 0
    for row in conn.execute(
        "SELECT r.*, EXISTS (SELECT 1 FROM reminder_firing f WHERE f.reminder_id = r.id AND f.item_occurrence = ?1) "
        "AS came, EXISTS (SELECT 1 FROM hour_done h WHERE h.reminder_id = r.id AND h.occurrence = ?1) AS closed "
        "FROM reminder r WHERE r.item_id = ?2 AND r.days_before = 0",
        (day.isoformat(), item["id"]),
    ).fetchall():
        ahead = _ahead(row, zone, day)
        if ahead is None and not row["came"] and not row["closed"]:
            continue
        repeat += row["state"] != "cancelled" and Rule.from_json(row["rule"]).kind != "once"
        moment = place(day, time.fromisoformat(row["at_time"]), zone) if ahead is None else ahead
        found.append(
            Hour(
                int(row["id"]),
                f"{moment.astimezone(zone):%H:%M}",
                moment.timestamp(),
                frozenset(json.loads(row["recipients"])),
                ahead is None or moment.timestamp() <= now,  # moved since it came: its new time is what counts
                bool(row["closed"]),
                row["state"] == "cancelled",
            )
        )
    return sorted(found, key=lambda hour: (hour.moment, hour.reminder)) if repeat > 1 else []


def _ahead(row: sqlite3.Row, zone: ZoneInfo, day: date) -> datetime | None:
    """The moment of that day an active reminder has not sent yet; a first one that comes soon instead of its hour."""
    if row["state"] != "active":
        return None
    rule, start = Rule.from_json(row["rule"]), date.fromisoformat(row["start_date"])
    sent = datetime.fromtimestamp(float(row["fired_until"]), UTC).astimezone(zone)
    soon = row["first_at"] is not None and float(row["first_at"]) > float(row["fired_until"])
    if soon and occurrence_for(rule, start, 0, sent.date()) == day:
        return datetime.fromtimestamp(float(row["first_at"]), UTC).astimezone(zone)
    at, midnight = time.fromisoformat(row["at_time"]), time(0)
    before = place(day, midnight, zone) - timedelta(seconds=1)
    for moment in occurrences(rule, start, at, zone, before, place(day + timedelta(days=1), midnight, zone)):
        if moment.astimezone(zone).date() == day and moment > sent:
            return moment
    return None


def of_person(hours: Sequence[Hour], person: str) -> list[Hour]:
    """Those that remind the person; of a thing that reminds only others, all."""
    return [hour for hour in hours if person in hour.people] or list(hours)


def close(conn: sqlite3.Connection, reminders: Collection[int], occurrence: str, done_by: str, now: float) -> None:
    conn.executemany(
        "INSERT OR IGNORE INTO hour_done(reminder_id, occurrence, done_by, done_at) VALUES (?, ?, ?, ?)",
        [(reminder, occurrence, done_by, now) for reminder in sorted(reminders)],
    )


def reopen(conn: sqlite3.Connection, reminder: int, occurrence: str) -> None:
    conn.execute("DELETE FROM hour_done WHERE reminder_id = ? AND occurrence = ?", (reminder, occurrence))


def last_mark(
    conn: sqlite3.Connection, reminders: Collection[int], occurrence: str | None = None
) -> sqlite3.Row | None:
    """The newest mark of these reminders, of that day if one is given."""
    row: sqlite3.Row | None = conn.execute(
        f"SELECT * FROM hour_done WHERE reminder_id IN ({','.join('?' * len(reminders))}) "
        "AND (? IS NULL OR occurrence = ?) ORDER BY done_at DESC, rowid DESC LIMIT 1",
        (*reminders, occurrence, occurrence),
    ).fetchone()
    return row
