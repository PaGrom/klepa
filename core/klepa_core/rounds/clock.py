"""When a round is due (#638): at each person's own times, and when Klepa or the person set another look.

A round is a row in `round`, one for each person and time, so a restart gives none twice. Nothing starts it here. While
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
from typing import Any
from zoneinfo import ZoneInfo

from ..db import transaction
from ..events import EventLog
from ..recurrence import in_quiet_hours, place

LATE_SECONDS = 3 * 3600.0
TALK_SECONDS = 300.0  # after the last message of a talk
UNANSWERED_SECONDS = 3600.0  # an older message without an answer holds nothing up
MOST_A_DAY = 2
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


@dataclass(frozen=True)
class _Due:
    person: str
    slot: str
    at: float
    again: int | None = None


class Clock:
    """`chats`: each member's Telegram id."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        chats: Mapping[str, int],
        zone: ZoneInfo,
        quiet: tuple[time_of_day, time_of_day],
        used: Callable[[], Awaitable[float | None]],
        events: EventLog,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.conn, self.chats, self.zone, self.quiet = conn, chats, zone, quiet
        self.used, self.events, self.clock = used, events, clock
        self._why: dict[tuple[str, str], str] = {}  # what a time that waits is waiting for

    async def tick(self) -> int:
        """Queues what is due; how many. One person's round does not wait for the other's: they run one by one."""
        return sum([await self._one(due) for due in self._due()])

    # ---- what is due -------------------------------------------------------------------------------------------------
    def _due(self) -> list[_Due]:
        """Each person's times that came and have no row yet, the oldest first."""
        now, found = self.clock(), list[_Due]()
        today = datetime.fromtimestamp(now, self.zone).date()
        prefs = self.conn.execute("SELECT * FROM round_pref WHERE on_since IS NOT NULL ORDER BY person_id").fetchall()
        for pref in prefs:
            person = str(pref["person_id"])
            if person not in self.chats:
                continue
            hours = [time_of_day.fromisoformat(one) for one in json.loads(pref["times"])]
            for day in (today - timedelta(days=1), today):
                if day.isoweekday() in json.loads(pref["days"]):
                    found += [self._at(person, day, hour) for hour in sorted(set(hours))]
            found += [
                _Due(person, f"again:{row['id']}", float(row["at"]), int(row["id"]))
                for row in self.conn.execute(
                    "SELECT * FROM round_again WHERE person_id = ? AND state = 'waiting' AND at <= ?", (person, now)
                )
            ]
            since = float(pref["on_since"])
            found = [one for one in found if one.person != person or since <= one.at <= now]
        there = {(row[0], row[1]) for row in self.conn.execute("SELECT person_id, slot FROM round")}
        return sorted((one for one in found if (one.person, one.slot) not in there), key=lambda one: one.at)

    def _at(self, person: str, day: date, hour: time_of_day) -> _Due:
        return _Due(person, f"{day.isoformat()} {hour:%H:%M}", place(day, hour, self.zone).timestamp())

    async def _one(self, due: _Due) -> bool:
        key = (due.person, due.slot)
        if self.clock() >= due.at + LATE_SECONDS:
            self._row(due, "skipped", self._why.pop(key, "late"))
            return False
        why = await self._against(due.person)
        if why is not None:
            self._why[key] = why
            return False
        self._why.pop(key, None)
        self._row(due, "queued", None)
        return True

    def _row(self, due: _Due, state: str, why: str | None) -> None:
        now = self.clock()
        with transaction(self.conn):
            made = self.conn.execute(
                "INSERT OR IGNORE INTO round(person_id, slot, state, why, queued_at, ended_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (due.person, due.slot, state, why, now, now if state == "skipped" else None),
            ).rowcount
            if due.again is not None:
                self.conn.execute(
                    "UPDATE round_again SET state = ? WHERE id = ?",
                    ("dropped" if state == "skipped" else "done", due.again),
                )
        if made:
            self.events.log(f"round_{state}", {} if why is None else {"why": why})

    # ---- what stands against it --------------------------------------------------------------------------------------
    async def _against(self, person: str) -> str | None:
        """One word on why this person has no round now."""
        now = self.clock()
        moment = datetime.fromtimestamp(now, self.zone)
        if in_quiet_hours(moment, self.quiet, self.zone):
            return "quiet"
        if self._has("SELECT 1 FROM round WHERE person_id = ? AND state IN ('queued', 'picking', 'running')", person):
            return "running"
        if self._has("SELECT 1 FROM find WHERE person_id = ? AND state = 'waiting'", person):
            return "waiting"
        midnight = place(moment.date(), time_of_day(), self.zone).timestamp()
        sent = "SELECT COUNT(*) FROM find WHERE person_id = ? AND state = 'sent' AND sent_at >= ?"
        if self.conn.execute(sent, (person, midnight)).fetchone()[0] >= MOST_A_DAY:
            return "enough"
        if self._talks(self.chats[person], now):
            return "talk"
        used = await self.used()
        if used is None:
            return "unknown"
        return "limit" if used > MOST_USED else None

    def _talks(self, chat: int, now: float) -> bool:
        """They wrote a moment ago, or a turn of theirs runs or waits for its answer."""
        return self._has(
            "SELECT 1 FROM host_message WHERE sender_id = ? AND cancelled_at IS NULL "
            "AND (date > ? OR (answered_at IS NULL AND missed_at IS NULL AND date > ?))",
            chat, now - TALK_SECONDS, now - UNANSWERED_SECONDS,
        ) or self._has(
            "SELECT 1 FROM host_run WHERE sender_id = ? AND ended_at IS NULL AND expires_at > ?", chat, now
        )  # fmt: skip

    def _has(self, sql: str, *given: object) -> bool:
        return self.conn.execute(f"{sql} LIMIT 1", given).fetchone() is not None
