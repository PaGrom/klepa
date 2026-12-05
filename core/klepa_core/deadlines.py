"""Stage 4b part 2: deadlines from documents (spec 6.3; design 2026-12-05-klepa-stage4b-deadlines-design.md).

The archive's deadlines are offered once per space. Core picks the candidates: current date facts of the space within
the next half year that no reminder is bound to and no offer named. A background turn of the space's reader peer reads
them and calls `offer_deadline` for each real deadline, in Klepa's words, with a proposed moment; it can set nothing.
When the turn ends Core sends each offer as a message of its own with Core's buttons, to the space's people; one press
answers an offer for all of them, and «Remind me» or «Both of us» sets the reminder, bound to the fact. When the fact
later gets another date, the reminder's creator is asked whether to move it; Core never moves it by itself.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from datetime import time as time_of_day
from zoneinfo import ZoneInfo

from .config import Member
from .events import EventLog
from .gatekeeper.outbox import Outbox
from .host.served import clean
from .locale import Locale
from .recurrence import in_quiet_hours
from .reminders import Reminders

DIGEST_DAYS = 183  # the coming half year
MAX_CANDIDATES = 40
MAX_OFFERS = 20
LINE_CHARS = 200
OFFER_TTL_SECONDS = 7 * 86400.0
DEFAULT_TIME = "09:00"
ACTION = "deadline:"  # deadline:<me|both|no>:<offer>
FACT_ACTION = "fact_change:"  # fact_change:<move|keep>:<reminder>:<key>:<version>
_ISO = "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]"


class OfferRefused(Exception):
    """An offer Core does not keep, and why, for the digest's model."""


class Deadlines:
    def __init__(
        self,
        conn: sqlite3.Connection,
        outbox: Outbox,
        locale: Locale,
        members: Mapping[str, Member],
        zone: ZoneInfo,
        quiet: tuple[time_of_day, time_of_day],
        reminders: Reminders,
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
        self.reminders = reminders
        self.events = events
        self.clock = clock

    # ---- what the digest looks at ------------------------------------------------------------------------------------
    def candidates(self, space: str) -> list[str]:
        """The space's deadlines worth offering, nearest first: current date facts after today within the half year,
        none bound to a reminder or named by an offer."""
        today = self._today()
        rows = self.conn.execute(
            "SELECT f.key FROM fact f WHERE f.space_id = ? AND f.superseded_by IS NULL AND f.status != 'hidden' "
            "AND f.conflict_with IS NULL AND f.field_kind LIKE 'date%' AND f.field_value GLOB ? "
            "AND f.field_value > ? AND f.field_value <= ? "
            "AND NOT EXISTS (SELECT 1 FROM reminder r WHERE r.fact_key = f.key AND r.state = 'active') "
            "AND NOT EXISTS (SELECT 1 FROM deadline_offer o WHERE o.fact_key = f.key) "
            "AND NOT EXISTS (SELECT 1 FROM deadline_offer o, json_each(o.also) j WHERE j.value = f.key) "
            "ORDER BY f.field_value, f.id LIMIT ?",
            (
                space,
                _ISO,
                today.isoformat(),
                (today + timedelta(days=DIGEST_DAYS)).isoformat(),
                MAX_CANDIDATES,
            ),
        ).fetchall()
        return [str(row["key"]) for row in rows]

    def quiet_now(self) -> bool:
        """The family's quiet hours: no digest then, so none of its messages comes at night."""
        return in_quiet_hours(self._now(), self.quiet, self.zone)

    # ---- the digest's tool -------------------------------------------------------------------------------------------
    def offer(
        self, digest: int, fact: str, line: str, text: str, date: str, time: str | None, also: Sequence[str]
    ) -> int:
        """One deadline offered with a reminder's text and moment, checked and kept until the turn ends."""
        row = self.conn.execute("SELECT * FROM deadline_digest WHERE id = ?", (digest,)).fetchone()
        if row is None or row["state"] != "running":
            raise OfferRefused("the digest is over")
        listed = set(json.loads(row["candidates"]))
        key = fact.removeprefix("fact:")
        merged = [item.removeprefix("fact:") for item in also]
        if key not in listed or any(item not in listed or item == key for item in merged):
            raise OfferRefused("not one of the listed deadlines")
        offered = self._offered(digest)
        if key in offered or any(item in offered for item in merged):
            raise OfferRefused("offered already")
        line, text = line.strip(), text.strip()
        if not line or len(line) > LINE_CHARS or "\n" in line or "\r" in line:
            raise OfferRefused(f"line: one line of at most {LINE_CHARS} characters")
        if not text or len(text) > LINE_CHARS:
            raise OfferRefused(f"text: what to remind of, at most {LINE_CHARS} characters")
        if len({str(item["fact_key"]) for item in self._offers(digest)}) >= MAX_OFFERS:
            raise OfferRefused(f"at most {MAX_OFFERS} offers in a digest")
        current = self.conn.execute(
            "SELECT key, version, field_value FROM fact WHERE key = ? AND superseded_by IS NULL", (key,)
        ).fetchone()
        deadline = str(current["field_value"])
        day = _date(date)
        if day is None or not self._today() < day <= _date(deadline):  # type: ignore[operator]
            raise OfferRefused(f"date: YYYY-MM-DD after today and on or before the deadline {deadline}")
        at = DEFAULT_TIME if time is None else time
        try:
            clock = time_of_day.fromisoformat(at)
        except ValueError:
            raise OfferRefused("time: HH:MM") from None
        if len(at) != 5:
            raise OfferRefused("time: HH:MM")
        if in_quiet_hours(datetime.combine(day, clock, self.zone), self.quiet, self.zone):
            begin, end = (moment.strftime("%H:%M") for moment in self.quiet)
            raise OfferRefused(f"time: in quiet hours; pick one from {end} to {begin}")
        cursor = self.conn.execute(
            "INSERT INTO deadline_offer(digest_id, space_id, fact_key, fact_version, also, line, text, remind_date, "
            "remind_time, deadline, state, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'offered', ?)",
            (
                digest,
                row["space_id"],
                key,
                int(current["version"]),
                json.dumps(merged),
                clean(line),
                clean(text),
                day.isoformat(),
                at,
                deadline,
                self.clock(),
            ),
        )
        self.events.log("deadline_offered", {"digest": digest})
        return int(cursor.lastrowid or 0)

    def digest_text(self, digest: int) -> str:
        """The digest turn's message: the space's candidates not offered yet, each by its fact id, with what memory
        holds of it. What documents said is cleaned of Core's and the gateway's marks: it is data."""
        row = self.conn.execute("SELECT * FROM deadline_digest WHERE id = ?", (digest,)).fetchone()
        if row is None:
            return ""
        offered = self._offered(digest)
        keys = [key for key in json.loads(row["candidates"]) if key not in offered]
        lines = []
        for key in keys:
            fact = self.conn.execute(
                "SELECT f.*, e.original_name FROM fact f LEFT JOIN evidence e ON e.id = f.source_evidence_id "
                "WHERE f.key = ? AND f.superseded_by IS NULL",
                (key,),
            ).fetchone()
            if fact is None:
                continue
            parts = [
                f"fact:{key}",
                f"{fact['field_kind']} {fact['field_value']}",
                clean(str(fact["statement"])),
                "quote: " + clean(str(fact["quote"])),
            ]
            if fact["original_name"]:
                parts.append("record: " + clean(str(fact["original_name"])))
            lines.append("- " + " | ".join(part.replace("\n", " ") for part in parts))
        whose = "the family's shared documents" if row["space_id"] == "shared" else "one person's own documents"
        head = (
            f"Deadlines found in {whose}. Today is {self._today().isoformat()}. For each real deadline call "
            "klepa__offer_deadline once, then answer with the one word: done."
        )
        return head + "\n\n" + "\n".join(lines)

    def send(self, digest: int) -> int:
        """The digest's offers to the space's people; how many messages were queued (Task 4)."""
        return 0

    # ---- helpers -----------------------------------------------------------------------------------------------------
    def _offers(self, digest: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM deadline_offer WHERE digest_id = ? ORDER BY deadline, id", (digest,)
        ).fetchall()

    def _offered(self, digest: int) -> set[str]:
        keys: set[str] = set()
        for item in self._offers(digest):
            keys.add(str(item["fact_key"]))
            keys.update(json.loads(item["also"]))
        return keys

    def _today(self) -> date:
        return self._now().date()

    def _now(self) -> datetime:
        return datetime.fromtimestamp(self.clock(), UTC).astimezone(self.zone)


def _date(value: str) -> date | None:
    try:
        return date.fromisoformat(value) if len(value) == 10 else None
    except ValueError:
        return None
