"""Reminders in the model's words (2026-12-18): as a reminder fires, each message of it is written by a turn.

Reminders (reminders.py) records one `reminder_words` row per recipient and repeat instead of sending its template.
The voice starts a turn for each, at once and beside whatever the reader runs: a background turn of the recipient's
reader peer, on a session of its own (`turns.say_key`), so the reader's deletion of its jobs' sessions never cuts it.
The turn may only call `say_reminder`, which sends the words with the buttons. The template goes instead when the turn
cannot start (no reader, the host not running, the gateway refused), ends without words, or takes longer than
reminders.WORDS_SECONDS. Each message goes once; the session is deleted after.
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from collections.abc import Awaitable, Callable

from ..events import EventLog
from ..reminders import Reminders
from .queue import HostQueue
from .turns import say_key

TICK_SECONDS = 1.0


class ReminderVoice:
    def __init__(
        self,
        conn: sqlite3.Connection,
        queue: HostQueue,
        reminders: Reminders,
        launch: Callable[[int], Awaitable[bool]],
        delete_session: Callable[[str], Awaitable[bool]],
        running: Callable[[], bool],
        events: EventLog,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.conn = conn
        self.queue = queue
        self.reminders = reminders
        self.launch = launch
        self.delete_session = delete_session
        self.running = running
        self.events = events
        self.clock = clock
        self.wake = asyncio.Event()

    def is_turn(self, host_message_id: int) -> bool:
        """Whether a background message is a reminder message's turn."""
        row = self.conn.execute("SELECT 1 FROM reminder_words WHERE host_message_id = ?", (host_message_id,))
        return row.fetchone() is not None

    def on_end(self, host_message_id: int, ok: bool) -> None:
        """The turn is over: without its words (failed, or never called the tool), the template goes now."""
        row = self.conn.execute(
            "SELECT id FROM reminder_words WHERE host_message_id = ? AND state = 'running'", (host_message_id,)
        ).fetchone()
        if row is not None:
            self.reminders.fall_back(int(row[0]))
            self.events.log("reminder_words_ended", {"ok": ok})
            self.wake.set()

    def recover(self) -> None:
        """A turn Core's restart cut: its template, once."""
        for row in self.conn.execute("SELECT id FROM reminder_words WHERE state = 'running'").fetchall():
            self.reminders.fall_back(int(row[0]))

    async def step(self) -> None:
        peers = {space: peer for peer, space in self.queue.peers.reader_peers().items()}
        queued = self.conn.execute("SELECT id, person_id FROM reminder_words WHERE state = 'queued' ORDER BY id")
        for row in queued.fetchall():
            words, peer = int(row["id"]), peers.get(f"personal:{row['person_id']}")
            if peer is None or not self.running():
                self.reminders.fall_back(words)
                continue
            message = self.queue.add_reminder(words, peer)
            if not await self.launch(message):
                self.reminders.fall_back(words)
        self.reminders.fall_back_due()
        ended = self.conn.execute(
            "SELECT id, host_message_id FROM reminder_words WHERE state IN ('said', 'fallback', 'dropped') "
            "AND host_message_id IS NOT NULL AND session_gone = 0"
        ).fetchall()
        for row in ended:
            if await self.delete_session(say_key(int(row["host_message_id"]))):
                self.conn.execute("UPDATE reminder_words SET session_gone = 1 WHERE id = ?", (row["id"],))
                self.queue.retire(int(row["host_message_id"]))

    async def run(self, stop: asyncio.Event) -> None:
        self.recover()
        while not stop.is_set():
            await self.step()
            self.wake.clear()
            stopped = asyncio.ensure_future(stop.wait())
            woken = asyncio.ensure_future(self.wake.wait())
            await asyncio.wait({stopped, woken}, timeout=TICK_SECONDS, return_when=asyncio.FIRST_COMPLETED)
            for task in (stopped, woken):
                task.cancel()
