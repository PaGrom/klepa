"""Silence (spec 9.3, acceptance 20; docs/architecture.md: Service bot and health).

A person's message issued to the host and not answered for ten minutes is an alert to the owner. Any answer counts,
the interim one included: that is what `answered_at` records. Not checked in HOLD and STOPPED. The ten minutes run
on the monotonic clock, which stops while the Mac sleeps, so a message issued just before sleep is not silent at
wake; the wall-clock age must be ten minutes too. Each message is alerted once (once more after a Core restart, if
it is less than a day old). A message whose turn ended normally is not silent: the turn chose its answer, maybe a
document or offered answers sent another way, maybe no words at all.
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from collections.abc import Callable

from .aio import sleep_or_stop
from .alerts import Alerts

SILENCE_SECONDS = 600.0
LOOKBACK_SECONDS = 24 * 3600.0  # what is alerted lives in memory: a restarted Core counts only the last day again
TICK_SECONDS = 60.0


class Silence:
    def __init__(
        self,
        conn: sqlite3.Connection,
        alerts: Alerts,
        running: Callable[[], bool],
        *,
        clock: Callable[[], float] = time.time,
        mono: Callable[[], float] = time.monotonic,
    ) -> None:
        self.conn = conn
        self.alerts = alerts
        self.running = running
        self.clock = clock
        self.mono = mono
        self.tick_seconds = TICK_SECONDS
        self._first_seen: dict[int, float] = {}  # message id -> monotonic time it was first seen unanswered
        self._alerted: set[int] = set()

    def check(self) -> int:
        """Alert the silent messages not alerted yet. Returns how many were alerted now."""
        if not self.running():
            self._first_seen.clear()  # HOLD and STOPPED do not count
            return 0
        rows = self.conn.execute(
            "SELECT m.id, u.issued_at FROM host_message m JOIN host_update u ON u.host_message_id = m.id "
            "WHERE m.kind IN ('text', 'attachment') AND m.answered_at IS NULL AND m.cancelled_at IS NULL "
            "AND u.issued_at > ? AND NOT EXISTS "
            "(SELECT 1 FROM host_run r WHERE r.host_message_id = m.id AND r.succeeded = 1)",
            (self.clock() - LOOKBACK_SECONDS,),
        ).fetchall()
        mono, wall = self.mono(), self.clock()
        issued = {int(row["id"]): float(row["issued_at"]) for row in rows}
        self._first_seen = {key: seen for key, seen in self._first_seen.items() if key in issued}
        self._alerted &= issued.keys()
        for key in issued:
            self._first_seen.setdefault(key, mono)
        due = [
            key
            for key, at in issued.items()
            if key not in self._alerted
            and mono - self._first_seen[key] >= SILENCE_SECONDS
            and wall - at >= SILENCE_SECONDS
        ]
        if not due or not self.alerts.raise_("silence", count=len(due)):
            return 0
        self._alerted.update(due)
        return len(due)

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            self.check()
            await sleep_or_stop(stop, self.tick_seconds)
