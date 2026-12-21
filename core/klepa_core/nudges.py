"""Bills PR 2b: a nudged bill (`item.nudge = 1`) reminds its one person two days before each open period's due day
and every morning from that day until it is paid (never the day before). All of one person's bills of a morning make
one message, written by the model in a turn like the week summary's, or Core's template after ten minutes; a ✅ per
bill closes exactly the periods its line stood for (design 2026-12-21-klepa-bills-and-summaries-design.md, R2.0.1-3,
R2.6, R3.4, R4.5, R5.1). Nothing here touches `reminder` rows: a nudged bill has none."""

from __future__ import annotations

import json
import sqlite3
import time as _time
from collections.abc import Callable, Mapping, Sequence
from datetime import date, timedelta
from datetime import time as time_of_day

from . import matters
from .config import Member
from .db import transaction
from .events import EventLog
from .gatekeeper.outbox import Outbox
from .host.served import clean
from .locale import Locale
from .reminders import Reminders

NUDGE_AT = time_of_day(9, 0)  # local: with the week summary, which goes first on a Monday
LEAD_DAYS = 2  # two days before; then from the due day on
NUDGE_TURN_SECONDS = 600.0  # the model's text, or the template after this
BUTTON_SECONDS = 24 * 3600.0  # the next morning brings a new message
NUDGE_ACTION = "nudge_paid:"
TEXT_CHARS = 1000


class NudgeRefused(Exception):
    """A nudge's write the turn must fix: the message says what."""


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
        self.turns = False  # a reader writes the text; without one Core's template goes at once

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

    # ---- the turn ----------------------------------------------------------------------------------------------------
    def _lines(self, nudge: int) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM bill_nudge_line WHERE nudge_id = ? ORDER BY id", (nudge,)).fetchall()

    def turn_text(self, nudge: int) -> str:
        """The nudge turn's message: each bill by id with its periods and how they stand today, as data, cleaned of
        Core's and the gateway's marks."""
        row = self.conn.execute("SELECT * FROM bill_nudge WHERE id = ?", (nudge,)).fetchone()
        if row is None:
            return ""
        today = date.fromisoformat(str(row["day"]))
        member = self.members.get(str(row["person_id"]))
        name = clean(member.name) if member is not None else "the person"
        lines = []
        for line in self._lines(nudge):
            for ident in json.loads(line["row_ids"]):
                period = self.conn.execute("SELECT * FROM due_period WHERE id = ?", (ident,)).fetchone()
                if period is None:
                    continue
                due = date.fromisoformat(str(period["due_on"]))
                when = "due today" if due == today else (
                    f"due in {(due - today).days} days" if due > today else f"{(today - due).days} days late"
                )  # fmt: skip
                parts = [f"n{line['id']}", str(line["text"]), str(period["label"] or due.isoformat()),
                         f"due {due.isoformat()}", when]  # fmt: skip
                lines.append("- " + " | ".join(" ".join(clean(part).split()) for part in parts))
        head = (
            f"The bills {name} pays, this morning ({today.isoformat()} {today.strftime('%A')}). A line per period; "
            "lines with one id are one bill. Write the message and call klepa__write_nudge with it and every id, "
            "each once, then answer with the one word: done."
        )
        return head + "\n\n" + "\n".join(lines)

    def write(self, nudge: int, text: str, ids: Sequence[str]) -> None:
        """The turn's text, kept only when it names exactly the nudge's bills."""
        row = self.conn.execute("SELECT state FROM bill_nudge WHERE id = ?", (nudge,)).fetchone()
        if row is None or row["state"] != "running":
            raise NudgeRefused(
                "the nudge is written" if row is not None and row["state"] == "written" else "the nudge is over"
            )
        listed = {f"n{line['id']}" for line in self._lines(nudge)}
        if set(ids) != listed or len(ids) != len(listed):
            raise NudgeRefused("ids: every listed id, each once, and no other")
        text = text.strip()
        if not text or len(text) > TEXT_CHARS:
            raise NudgeRefused(f"text: the message, at most {TEXT_CHARS} characters")
        self.conn.execute(
            "UPDATE bill_nudge SET state = 'written', text = ?, ended_at = ? WHERE id = ? AND state = 'running'",
            (text, self.clock(), nudge),
        )
        self.events.log("nudge_written", {})
