"""Channel mode (v3 phase 1b-2): the message ledger's misses.

Every member's text OpenClaw read is a ledger row (a host_message, host/intake.py), and a run that answers it closes
it (TurnRegistry.close). A row still open ten minutes on, with no run of it alive, is a miss: Core tells the person,
under their message and in its tab, that it got no answer, once. The owner hears of it from the silence alert
(silence.py), which counts these rows too. Time with the gateway down does not count, nor time the Mac sleeps: the ten
minutes run on the monotonic clock while the gateway runs, and on the wall clock as well. Recovery (1b-2b) will answer
what can still be answered before it is a miss.
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from collections.abc import Callable

from ..aio import sleep_or_stop
from ..events import EventLog
from ..gatekeeper.outbox import Outbox
from ..journal import InboundJournal
from ..locale import Locale

MISS_SECONDS = 600.0
TICK_SECONDS = 30.0
# a row from before (v2's, at the switchover) is never told: a v2 turn may end with no words, and it was long ago
LOOKBACK_SECONDS = 24 * 3600.0


class Ledger:
    def __init__(
        self,
        conn: sqlite3.Connection,
        journal: InboundJournal,
        outbox: Outbox,
        locale: Locale,
        events: EventLog,
        running: Callable[[], bool],
        *,
        clock: Callable[[], float] = time.time,
        mono: Callable[[], float] = time.monotonic,
        miss_after: float = MISS_SECONDS,
    ) -> None:
        self.conn = conn
        self.journal = journal
        self.outbox = outbox
        self.locale = locale
        self.events = events
        self.running = running
        self.clock = clock
        self.mono = mono
        self.miss_after = miss_after
        self.tick_seconds = TICK_SECONDS
        self._first_seen: dict[int, float] = {}  # row id -> monotonic time this Core first saw it open

    def sweep(self) -> int:
        """Tell the misses not told yet; how many were told now."""
        if not self.running():
            self._first_seen.clear()
            return 0
        now, mono = self.clock(), self.mono()
        rows = self.conn.execute(
            "SELECT m.id, m.chat_id, m.message_id, m.source_update_id, m.created_at FROM host_message m "
            "WHERE m.kind = 'text' AND m.answered_at IS NULL AND m.missed_at IS NULL AND m.cancelled_at IS NULL "
            "AND m.joined_to IS NULL AND NOT EXISTS (SELECT 1 FROM host_run r WHERE r.host_message_id = m.id "
            "AND ((r.expires_at > ? AND r.ended_at IS NULL) OR r.succeeded = 1)) AND m.created_at > ?",
            (now, now - LOOKBACK_SECONDS),
        ).fetchall()
        open_ids = {int(row["id"]) for row in rows}
        self._first_seen = {key: at for key, at in self._first_seen.items() if key in open_ids}
        missed = 0
        for row in rows:
            seen = self._first_seen.setdefault(int(row["id"]), mono)
            if mono - seen < self.miss_after or now - float(row["created_at"]) < self.miss_after:
                continue
            self._miss(row, now)
            missed += 1
        return missed

    def _miss(self, row: sqlite3.Row, now: float) -> None:
        message = (self.journal.get(int(row["source_update_id"])) or {}).get("message") or {}
        thread = message.get("message_thread_id") if message.get("is_topic_message") is True else None
        chat, message_id = int(row["chat_id"]), int(row["message_id"])
        self.conn.execute("UPDATE host_message SET missed_at = ? WHERE id = ?", (now, row["id"]))
        self.outbox.enqueue_text(
            f"lost:{chat}:{message_id}",
            chat,
            self.locale.text("message_lost"),  # it replies to the message: core.db keeps no word of it
            reply_to=message_id,
            thread=thread if isinstance(thread, int) else None,
        )
        self.events.log("message_lost", {"chat_id": chat})
        self._first_seen.pop(int(row["id"]), None)

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            self.sweep()
            await sleep_or_stop(stop, self.tick_seconds)
