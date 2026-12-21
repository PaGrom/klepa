"""Bills PR 2b: a nudged bill (`item.nudge = 1`) reminds its one person two days before each open period's due day
and every morning from that day until it is paid (never the day before). All of one person's bills of a morning make
one message, written by the model in a turn like the week summary's, or Core's template after ten minutes; a ✅ per
bill closes exactly the periods its line stood for (design 2026-12-21-klepa-bills-and-summaries-design.md, R2.0.1-3,
R2.6, R3.4, R4.5, R5.1). Nothing here touches `reminder` rows: a nudged bill has none."""

from __future__ import annotations

import json
import sqlite3
import time as _time
from collections.abc import Callable, Mapping
from datetime import date, timedelta
from datetime import time as time_of_day

from . import matters
from .config import Member
from .db import transaction
from .events import EventLog
from .gatekeeper.outbox import Outbox
from .locale import Locale
from .reminders import Reminders

NUDGE_AT = time_of_day(9, 0)  # local: with the week summary, which goes first on a Monday
LEAD_DAYS = 2  # two days before; then from the due day on
NUDGE_TURN_SECONDS = 600.0  # the model's text, or the template after this
BUTTON_SECONDS = 24 * 3600.0  # the next morning brings a new message
NUDGE_ACTION = "nudge_paid:"
TEXT_CHARS = 1000


class Nudges:
    def __init__(
        self,
        conn: sqlite3.Connection,
        outbox: Outbox,
        locale: Locale,
        members: Mapping[str, Member],
        reminders: Reminders,
        events: EventLog,
        *,
        clock: Callable[[], float] = _time.time,
    ) -> None:
        self.conn, self.outbox, self.locale, self.members = conn, outbox, locale, members
        self.reminders, self.events, self.clock = reminders, events, clock
        self.owner = next(person for person, member in members.items() if member.role == "owner")

    # ---- the morning's nudges ----------------------------------------------------------------------------------------
    def due_rows(self, person: str, today: date) -> dict[int, list[sqlite3.Row]]:
        """The person's open periods due this morning, by item, oldest first: two days before their day, and from
        their day on. A bill no longer kept (cancelled, its thing closed, a period after its end) has none."""
        found: dict[int, list[sqlite3.Row]] = {}
        for row in self.conn.execute(
            "SELECT r.*, i.space_id, i.nudge, i.source, i.created_by FROM due_period r JOIN item i ON i.id = r.item_id "
            "LEFT JOIN matter m ON m.id = i.matter_id "
            "WHERE r.state = 'open' AND i.state = 'open' AND i.nudge = 1 AND i.kind = 'due' "
            "AND (i.end_date IS NULL OR r.due_on <= i.end_date) AND (i.matter_id IS NULL OR m.state = 'open') "
            "AND (r.due_on <= ? OR r.due_on = ?) ORDER BY r.item_id, r.due_on, r.cycle",
            (today.isoformat(), (today + timedelta(days=LEAD_DAYS)).isoformat()),
        ):
            if matters.bill_person(row, self.owner) == person:
                found.setdefault(int(row["item_id"]), []).append(row)
        return found

    def queue(self, day: str) -> int:
        """The daily job at 09:00: one nudge for each person with bills due, once a day. How many were queued."""
        today = date.fromisoformat(day)
        queued = 0
        for person in self.members:
            try:  # one person's broken bills leave the others theirs
                due = self.due_rows(person, today)
            except Exception as exc:
                self.events.log("nudge_failed", {"error": type(exc).__name__})
                continue
            if not due:
                continue
            texts = {item: self._text(item) for item in due}
            template = "\n".join([self.locale.text("nudge_header"), *(self.line(texts[i], due[i]) for i in due)])
            with transaction(self.conn):
                cursor = self.conn.execute(
                    "INSERT OR IGNORE INTO bill_nudge(person_id, day, template, state, queued_at) "
                    "VALUES (?, ?, ?, 'queued', ?)",
                    (person, day, template, self.clock()),
                )
                if not cursor.rowcount:
                    continue
                for item, rows in due.items():
                    self.conn.execute(
                        "INSERT INTO bill_nudge_line(nudge_id, item_id, row_ids, text) VALUES (?, ?, ?, ?)",
                        (cursor.lastrowid, item, json.dumps([int(row["id"]) for row in rows]), texts[item]),
                    )
            queued += 1
        if queued:
            self.events.log("nudge_queued", {"nudges": queued})
        return queued

    async def on_day(self, day: str) -> None:
        """The daily job's form of `queue`."""
        self.queue(day)

    def _text(self, item: int) -> str:
        return str(self.conn.execute("SELECT text FROM item WHERE id = ?", (item,)).fetchone()[0])

    def line(self, text: str, rows: list[sqlite3.Row]) -> str:
        """Core's line for a bill: its text, and its periods when it has several or a named one."""
        if len(rows) == 1 and not rows[0]["label"]:
            return str(self.locale.text("nudge_line").format(text=text))
        named = self.locale.text("nudge_and").join(str(row["label"] or row["due_on"]) for row in rows)
        return str(self.locale.text("nudge_periods").format(text=text, periods=named))
