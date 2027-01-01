"""When a round is due (#638): at each person's own times, and when Klepa or the person set another look.

A round is a row in `round`, one for each person and time, so a restart gives none twice. While
something stands against it it waits, three hours at most; then the row says why there was none.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from datetime import time as time_of_day
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from ..db import transaction
from ..events import EventLog
from ..recurrence import in_quiet_hours, place

if TYPE_CHECKING:
    from .again import Again

LATE_SECONDS = 3 * 3600.0
KEPT_SECONDS = 24 * 3600.0  # a set look whose own time was missed goes along with the next round, this long
TALK_SECONDS = 300.0  # after the last message of a talk
UNANSWERED_SECONDS = 3600.0  # an older message without an answer holds nothing up
MOST_A_DAY = 2
NOT_STARTED = "not started"  # `round.why`: the gateway did not take it, or its run was refused before it began
MOST_USED = 60.0  # percent of the plan's five hours
LIMIT_SECONDS = 300.0
LIMIT_CALL_SECONDS = 20.0
_HOURS = re.compile(r"\s*5\s*h", re.IGNORECASE)


class Limit:
    """How much of the plan's five hours is used, in percent, as the gateway knows it; None: it cannot tell. `ask`: the
    gateway's `usage.status`, of whose answer only the numbers are taken."""

    def __init__(self, ask: Callable[[], Awaitable[Mapping[str, Any]]], *, clock: Callable[[], float] = time.time):
        self.ask, self.clock = ask, clock
        self._known: float | None = None
        self._until = 0.0

    async def used(self) -> float | None:
        if self.clock() >= self._until:
            try:
                self._known = five_hours(await self.ask())
            except Exception:  # whatever the gateway or the way to it had: a round can wait
                self._known = None
            self._until = self.clock() + LIMIT_SECONDS
        return self._known


def five_hours(answer: Mapping[str, Any]) -> float | None:
    """The fullest of the providers' five-hour windows."""
    found = []
    for provider in answer.get("providers") or []:
        for window in (provider.get("windows") or []) if isinstance(provider, Mapping) else []:
            used = window.get("usedPercent") if isinstance(window, Mapping) else None
            if isinstance(used, (int, float)) and not isinstance(used, bool) and _HOURS.match(str(window.get("label"))):
                found.append(float(used))
    return max(found, default=None)


def talks(conn: sqlite3.Connection, chat: int, now: float) -> bool:
    """They wrote a moment ago, or a turn of theirs runs or waits for its answer."""
    wrote = conn.execute(
        "SELECT 1 FROM host_message WHERE sender_id = ? AND cancelled_at IS NULL "
        "AND (date > ? OR (answered_at IS NULL AND missed_at IS NULL AND date > ?)) LIMIT 1",
        (chat, now - TALK_SECONDS, now - UNANSWERED_SECONDS),
    ).fetchone()
    runs = "SELECT 1 FROM host_run WHERE sender_id = ? AND ended_at IS NULL AND expires_at > ? LIMIT 1"
    return wrote is not None or conn.execute(runs, (chat, now)).fetchone() is not None


def enough(conn: sqlite3.Connection, person: str, now: float, zone: ZoneInfo) -> bool:
    """Today this person was told as much as one is told in a day."""
    midnight = place(datetime.fromtimestamp(now, zone).date(), time_of_day(), zone).timestamp()
    sent = "SELECT COUNT(*) FROM find WHERE person_id = ? AND state = 'sent' AND sent_at >= ?"
    return int(conn.execute(sent, (person, midnight)).fetchone()[0]) >= MOST_A_DAY


@dataclass(frozen=True)
class _Due:
    person: str
    slot: str
    at: float
    again: int | None = None
    most: int = 0  # how many rounds of their own times a day has


class Clock:
    """`chats`: each member's Telegram id. `again`: knows which of the looks that were set still have a matter."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        chats: Mapping[str, int],
        zone: ZoneInfo,
        quiet: tuple[time_of_day, time_of_day],
        used: Callable[[], Awaitable[float | None]],
        events: EventLog,
        *,
        again: Again | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.again = again
        self.conn, self.chats, self.zone, self.quiet = conn, chats, zone, quiet
        self.used, self.events, self.clock = used, events, clock
        self._why: dict[tuple[str, str], str] = {}  # what a time that waits is waiting for
        self._unread: set[str] = set()  # whose times cannot be read, said once

    async def tick(self) -> int:
        """Queues what is due; how many. One person's round does not wait for the other's: they run one by one."""
        self.conn.execute(
            "UPDATE round_again SET state = 'dropped' WHERE state = 'waiting' AND at < ?",
            (self.clock() - KEPT_SECONDS,),
        )
        if self.again is not None:
            self.again.drop_over(self.clock())
        return sum([await self._one(due) for due in self._due()])

    # ---- what is due -------------------------------------------------------------------------------------------------
    def _due(self) -> list[_Due]:
        """Each person's times that came and have no row yet: the oldest first, their own before those that were set,
        which go along with one of their own."""
        now, found = self.clock(), list[_Due]()
        today = datetime.fromtimestamp(now, self.zone).date()
        prefs = self.conn.execute("SELECT * FROM round_pref WHERE on_since IS NOT NULL ORDER BY person_id").fetchall()
        for pref in prefs:
            person = str(pref["person_id"])
            if person not in self.chats:
                continue
            try:
                hours = sorted({time_of_day.fromisoformat(one) for one in json.loads(pref["times"])})
                days = {int(one) for one in json.loads(pref["days"])}
            except (TypeError, ValueError) as exc:  # nobody else's rounds stop for it
                if person not in self._unread:
                    self._unread.add(person)
                    self.events.log("round_times_unread", {"error": type(exc).__name__})
                continue
            for day in (today - timedelta(days=1), today):
                if day.isoweekday() in days:
                    found += [self._at(person, day, hour, len(hours)) for hour in hours]
            found += [
                _Due(person, f"again:{row['id']}", float(row["at"]), int(row["id"]))
                for row in self.conn.execute(
                    "SELECT * FROM round_again WHERE person_id = ? AND state = 'waiting' AND at <= ?", (person, now)
                )
            ]
            since = float(pref["on_since"])
            found = [one for one in found if one.person != person or since <= one.at <= now]
        there = {(row[0], row[1]) for row in self.conn.execute("SELECT person_id, slot FROM round")}
        return sorted(
            (one for one in found if (one.person, one.slot) not in there),
            key=lambda one: (one.again is not None, one.at),
        )

    def _at(self, person: str, day: date, hour: time_of_day, most: int) -> _Due:
        return _Due(person, f"{day.isoformat()} {hour:%H:%M}", place(day, hour, self.zone).timestamp(), most=most)

    async def _one(self, due: _Due) -> bool:
        key = (due.person, due.slot)
        if due.again is not None and not self._has(
            "SELECT 1 FROM round_again WHERE id = ? AND state = 'waiting'", due.again
        ):
            return False  # a round of this tick has taken it along
        if self.clock() >= due.at + LATE_SECONDS:
            self._row(due, "skipped", self._why.pop(key, "late"))
            return False
        if due.again is None and self._had(due) >= due.most:  # they changed their times during the day
            self._row(due, "skipped", "enough")
            return False
        why = await self.against(due.person)
        if why is not None:
            self._why[key] = why
            return False
        self._why.pop(key, None)
        self._row(due, "queued", None)
        return True

    def _had(self, due: _Due) -> int:
        """The rounds of their own times this day had. One that never began was none (#1260)."""
        sql = (
            "SELECT COUNT(*) FROM round WHERE person_id = ? AND slot LIKE ? AND state != 'skipped' "
            "AND NOT (state = 'failed' AND why IS ?)"
        )
        return int(self.conn.execute(sql, (due.person, f"{due.slot[:10]} %", NOT_STARTED)).fetchone()[0])

    def _row(self, due: _Due, state: str, why: str | None) -> None:
        """The round's row. One that is queued takes along every look that was set and has come."""
        now = self.clock()
        with transaction(self.conn):
            made = self.conn.execute(
                "INSERT OR IGNORE INTO round(person_id, slot, state, why, queued_at, ended_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (due.person, due.slot, state, why, now, now if state == "skipped" else None),
            )
            if state == "queued" and made.rowcount:
                self.conn.execute(
                    "UPDATE round_again SET state = 'done', round_id = ? "
                    "WHERE person_id = ? AND state = 'waiting' AND at <= ?",
                    (made.lastrowid, due.person, now),
                )
        if made.rowcount:
            self.events.log(f"round_{state}", {} if why is None else {"why": why})

    # ---- what stands against it --------------------------------------------------------------------------------------
    async def against(self, person: str, but: int = 0) -> str | None:
        """One word on why this person has no round now. `but`: the round it is asked for, when there is one."""
        now = self.clock()
        moment = datetime.fromtimestamp(now, self.zone)
        if in_quiet_hours(moment, self.quiet, self.zone):
            return "quiet"
        on = "SELECT 1 FROM round WHERE person_id = ? AND id != ? AND state IN ('queued', 'picking', 'running')"
        if self._has(on, person, but):
            return "running"
        if self._has("SELECT 1 FROM find WHERE person_id = ? AND state = 'waiting'", person):
            return "waiting"
        if enough(self.conn, person, now, self.zone):
            return "enough"
        if talks(self.conn, self.chats[person], now):
            return "talk"
        used = await self.used()
        if used is None:
            return "unknown"
        return "limit" if used > MOST_USED else None

    def _has(self, sql: str, *given: object) -> bool:
        return self.conn.execute(f"{sql} LIMIT 1", given).fetchone() is not None
