"""What the time of a summary is like (#1209): what goes on over it, the birthdays in it, the person's own words of the
last days and their wishes. Context for the turn that writes the summary, never a list to tell; made when the turn is
made, so that what was forgotten since the summary was queued is not in it."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Sequence
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from .. import matters, whose_summaries
from ..dayfilter import says_secret
from ..daynotes import DayNotes
from ..host.recent import one_line
from ..knowledge import ASKED_REMINDER_KINDS, Knowledge, is_birthday
from ..recurrence import next_date
from ..set_before import Unsaid
from ..week import WeekItem
from .old import OLD_DAYS
from .own import Own

GAP_DAYS = 60  # between two days of one paper with the period between them: a stay, not an insurance
MOST_THINGS = 5
MOST_DAYS = 4  # of one paper
LINE_CHARS = 160
WORDS_CHARS = 300  # of one sentence or wish of their own
HOW = ("tone", "length", "naming", "format")  # the language is the instruction's
_ITEM = re.compile(r"[a-z]+(\d+)")


def _said(day: date) -> str:
    return f"{day:%A} {day.isoformat()}"


class Arounds:
    def __init__(self, own: Own, days: DayNotes, knowledge: Knowledge, zone: ZoneInfo) -> None:
        self.own, self.days, self.knowledge, self.zone = own, days, knowledge, zone
        self.conn: sqlite3.Connection = own.conn

    def make(self, person: str, start: date, end: date, items: Sequence[WeekItem]) -> str:
        """`items`: what the summary lists, and the events that lie over the whole period. A part with nothing in it is
        left out."""
        unsaid, out = Unsaid(self.conn, person, self.own.clock()), self._kept_out(person)
        told = self._told_facts(items)
        parts = {
            "Going on, from plans": [
                f"- {one_line(item.text, LINE_CHARS)}: already on, until {_said(item.until)}"
                for item in items if item.weight == "around" and item.until is not None
            ],
            "Going on, from papers (days of one paper; somebody may be there or away in between, or nothing goes on)":
                self._papers(person, start, end, unsaid, told | self._done_facts(start, end), out),
            "Birthdays": self._birthdays(person, start, end, unsaid, told | out),
            "What they wrote in the last seven days": self._notes(person),
            "What they wish for the summary": [
                f"- {one_line(wish, WORDS_CHARS)}" for wish in self.knowledge.wishes(person)
            ],
            "How they like to be answered": [
                f"- {row['kind']}: {one_line(row['value'], WORDS_CHARS)}"
                for row in self.knowledge.habits(person) if row["kind"] in HOW
            ],
        }  # fmt: skip
        found = ["\n".join([f"{title}:", *lines]) for title, lines in parts.items() if lines]
        return "\n\n".join([*found, f"The family's time zone: {self.zone.key}."])

    def _told_facts(self, items: Sequence[WeekItem]) -> set[str]:
        """The facts that what is listed was made from: their days are told already."""
        numbers = {  # a bill's is its period's
            int(found[1]) for item in items if not item.id.startswith(("p", "lp")) and (found := _ITEM.match(item.id))
        }
        return {
            str(row["fact_key"])
            for row in self.conn.execute("SELECT id, fact_key FROM item WHERE fact_key IS NOT NULL")
            if row["id"] in numbers
        }

    def _done_facts(self, start: date, end: date) -> set[str]:
        """The facts of what was to be done in the period and is. An event that is over is no such thing: guests who
        came this morning are there."""
        rows = self.conn.execute(
            "SELECT fact_key FROM item WHERE state = 'done' AND kind != 'event' AND fact_key IS NOT NULL "
            "AND on_date BETWEEN ? AND ?",
            (start.isoformat(), end.isoformat()),
        )
        return {str(row[0]) for row in rows}

    def _kept_out(self, person: str) -> set[str]:
        """The facts of what is kept out of this person's summaries: neither the plan nor its day is in one. Not a
        dropped plan's: that was a no to a reminder, not to knowing."""
        rows = self.conn.execute(
            f"SELECT i.* FROM item i WHERE i.state = 'open' AND NOT {whose_summaries.TOLD} AND i.fact_key IS NOT NULL",
            (person,),
        ).fetchall()
        return {str(row["fact_key"]) for row in rows if matters.item_visible(self.conn, person, row)}

    # ---- from papers -------------------------------------------------------------------------------------------------
    def _papers(self, person: str, start: date, end: date, unsaid: Unsaid, told: set[str], out: set[str]) -> list[str]:
        """The days of papers under their open things: guests on a ticket whose flights nobody wants to be reminded of
        are no plan, and still they are there. What goes on is one paper with a day in the period, or with one before
        and one after it: days of two papers may have nothing to do with each other."""
        found: list[tuple[int, int, str]] = []
        seen: set[str] = set()
        for matter in matters.open_matters(self.conn, person):
            if self.conn.execute("SELECT 1 FROM item WHERE matter_id = ? AND nudge = 1", (matter["id"],)).fetchone():
                continue  # a bill's days are the bill's
            for record in matters.records_of(self.conn, int(matter["id"])):
                paper = str(record["id"])
                if paper in seen or self.own.paper_kept(paper, but=person):
                    continue
                seen.add(paper)
                known = [one for one in self._days_of(person, paper) if str(one[1]["key"]) not in out]
                days, gap = _going_on(known, start, end, told)
                lines = [
                    f"{_said(day)}: {text}" for day, row in days
                    if (text := self._line(unsaid, str(row["statement"]), float(row["created_at"]), paper=True))
                ]  # fmt: skip
                if (len(lines) < len(days) and gap) or not lines:
                    continue  # one end of a stay alone says nothing of the time between
                title = self._line(unsaid, matters.title_of(self.conn, matter), float(matter["created_at"]))
                found.append((gap, len(found), f"- {title + ': ' if title else ''}{'; '.join(lines)}"))
        return [line for _, _, line in sorted(found)[:MOST_THINGS]]

    def _days_of(self, person: str, paper: str) -> list[tuple[date, sqlite3.Row]]:
        rows = self.own.facts(
            person,
            "f.source_kind = 'record' AND f.source_evidence_id = ? AND f.repeat IS NULL "
            "AND (f.field_kind = 'date' OR f.field_kind LIKE 'date:%') AND f.field_kind NOT LIKE ?",
            paper,
            ASKED_REMINDER_KINDS,
        )
        found = ((next_date(str(row["field_value"]), None, date.min), row) for row in rows)
        return sorted(((day, row) for day, row in found if day is not None), key=lambda one: (one[0], one[1]["id"]))

    @staticmethod
    def _line(unsaid: Unsaid, text: str, at: float, *, paper: bool = False, own: bool = False) -> str:
        """A text that others may have written, on one short line, without what this person is not to be told."""
        left = unsaid.left(text, at, paper=paper, own=own)
        return "" if says_secret(left) else one_line(left, LINE_CHARS)

    # ---- the others --------------------------------------------------------------------------------------------------
    def _birthdays(self, person: str, start: date, end: date, unsaid: Unsaid, told: set[str]) -> list[str]:
        found = []
        for row in self.own.facts(person, "f.repeat = 'yearly' AND f.field_kind LIKE 'date%'"):
            day = next_date(str(row["field_value"]), "yearly", start - timedelta(days=1))
            record = row["source_evidence_id"]
            if day is None or day > end or str(row["key"]) in told or not is_birthday(row):
                continue
            if record is not None and self.own.paper_kept(str(record), but=person):
                continue
            own = row["created_by"] == person and record is None
            if text := self._line(unsaid, str(row["statement"]), float(row["created_at"]), paper=record is not None,
                                  own=own):  # fmt: skip
                found.append((day, int(row["id"]), f"- {_said(day)}: {text}"))
        return [line for _, _, line in sorted(found)]

    def _notes(self, person: str) -> list[str]:
        """What they wrote themselves, as their day's notes have it, without what they keep; none for somebody whose
        days are not noted."""
        since = datetime.fromtimestamp(self.own.clock(), self.zone).date() - timedelta(days=OLD_DAYS)
        return [
            f'- {_said(one.day)}: "{one_line(one.text, WORDS_CHARS)}"'
            for one in self.days.standing(person) if one.day >= since and not self.own.kept(person, one.text)
        ]  # fmt: skip


def _going_on(
    days: Sequence[tuple[date, sqlite3.Row]], start: date, end: date, told: set[str]
) -> tuple[list[tuple[date, sqlite3.Row]], int]:
    """The days of one paper that say what goes on in the period, and the days between the two around it, 0 when one
    lies in it. A listed thing's own day in the period is told there."""
    inside = [one for one in days if start <= one[0] <= end and str(one[1]["key"]) not in told]
    before = next((one for one in reversed(days) if one[0] < start), None)
    after = next((one for one in days if one[0] > end), None)
    if inside:
        first, last = inside[0][0], inside[-1][0]
        ends = [one for one in (before, after) if one is not None
                and max(abs((one[0] - first).days), abs((one[0] - last).days)) <= GAP_DAYS]  # fmt: skip
        return sorted([*ends, *inside[: MOST_DAYS - len(ends)]], key=lambda one: (one[0], one[1]["id"])), 0
    if before is None or after is None or (gap := (after[0] - before[0]).days) > GAP_DAYS:
        return [], 0
    return [before, after], gap
