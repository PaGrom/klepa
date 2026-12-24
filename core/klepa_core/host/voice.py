"""Reminders in the model's words (2026-12-18): as a reminder fires, each message of it is written by a turn.

Reminders (reminders.py) records one `reminder_words` row per recipient and repeat instead of sending its template.
The voice starts a turn for each, at once and beside whatever the reader runs: a background turn of the recipient's
reader peer, on a session of its own (`turns.say_key`), so the reader's deletion of its jobs' sessions never cuts it.
The turn may only call `say_reminder`, which sends the words with the buttons. The template goes instead when the turn
cannot start (no reader, the host not running, the gateway refused), ends without words, or takes longer than
reminders.WORDS_SECONDS; Reminders' own loop sends that template too, whatever this loop does. Each message goes
once. A turn's session is deleted once the turn is over (or SESSION_GRACE_SECONDS after its message ended), only
while the host runs, and a failed delete waits.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from collections.abc import Awaitable, Callable

from ..events import EventLog
from ..reminders import WORDS_SECONDS, Reminders
from .queue import HostQueue
from .turns import say_key

TICK_SECONDS = 1.0
SESSION_GRACE_SECONDS = 600.0  # a turn whose end never came is surely over by then, and its session goes
# a failed session delete waits this long, doubled each time up to an hour. Short at first: right after a turn's end the
# gateway still puts its run away (#803). This loop waits, and not the delete, which would hold the other reminders
DELETE_WAIT_SECONDS = 2.0
DELETE_WAIT_MAX_SECONDS = 3600.0
LAUNCHES_AT_ONCE = 4

log = logging.getLogger(__name__)


class ReminderVoice:
    def __init__(
        self,
        conn: sqlite3.Connection,
        queue: HostQueue,
        reminders: Reminders,
        launch: Callable[[int], Awaitable[bool | None]],
        delete_session: Callable[[str], Awaitable[bool]],
        running: Callable[[], bool],
        events: EventLog,
        *,
        clock: Callable[[], float] = time.time,
        key: Callable[[int], str] = say_key,  # a message's session: on its recipient's agent (TurnRegistry.say_key)
    ) -> None:
        self.conn = conn
        self.key = key
        self.queue = queue
        self.reminders = reminders
        self.launch = launch
        self.delete_session = delete_session
        self.running = running
        self.events = events
        self.clock = clock
        self.wake = asyncio.Event()
        self._launching = asyncio.Semaphore(LAUNCHES_AT_ONCE)
        self._retry: dict[int, tuple[float, float]] = {}  # a message's next session delete, and its last wait

    def is_turn(self, host_message_id: int) -> bool:
        """Whether a background message is a reminder message's turn."""
        row = self.conn.execute("SELECT 1 FROM reminder_words WHERE host_message_id = ?", (host_message_id,))
        return row.fetchone() is not None

    def on_end(self, host_message_id: int, ok: bool) -> None:
        """The turn is over: its session may go, and without its words (failed, or never called the tool) the template
        goes now."""
        self.conn.execute("UPDATE reminder_words SET turn_over = 1 WHERE host_message_id = ?", (host_message_id,))
        row = self.conn.execute(
            "SELECT id FROM reminder_words WHERE host_message_id = ? AND state = 'running'", (host_message_id,)
        ).fetchone()
        if row is not None:
            self._guarded(self.reminders.fall_back, int(row[0]))
            self.events.log("reminder_words_ended", {"ok": ok})
        self.wake.set()

    def recover(self) -> None:
        """A turn Core's restart cut: its template, once."""
        for row in self.conn.execute("SELECT id FROM reminder_words WHERE state = 'running'").fetchall():
            self._guarded(self.reminders.fall_back, int(row[0]))

    def _guarded(self, act: Callable[[int], object], words: int) -> None:
        """One message that fails holds no other (review of #439): logged, and the next pass tries it again."""
        try:
            act(words)
        except Exception as exc:
            log.warning("a reminder message failed: %s", type(exc).__name__)
            self.events.log("reminder_words_failed", {"error": type(exc).__name__})

    async def _start(self, words: int, peer: int | None) -> None:
        """A turn for one message, or the template at once: no reader, the host not running, the message without a
        sense any more, or too old for words."""
        try:
            if peer is None or not self.running():  # no turn to start: no place in the line to wait for (#440)
                self.reminders.fall_back(words)
                return
            async with self._launching:  # a few at a time: quiet hours' end may bring many at once
                fresh = self.conn.execute(  # looked at once its turn to start came: it may have waited
                    "SELECT 1 FROM reminder_words WHERE id = ? AND state = 'queued' AND due_at > ?",
                    (words, self.clock() - WORDS_SECONDS),
                ).fetchone()
                if not self.running() or fresh is None or not self.reminders.words_current(words):
                    self.reminders.fall_back(words)
                    return
                message = self.queue.add_reminder(words, peer)
                launched = await self.launch(message)
            if not launched:
                self.reminders.fall_back(words)
        except Exception as exc:
            log.warning("a reminder message failed: %s", type(exc).__name__)
            self.events.log("reminder_words_failed", {"error": type(exc).__name__})

    async def step(self) -> None:
        self.reminders.fall_back_due()  # first: nothing below may make a template late
        peers = {space: peer for peer, space in self.queue.peers.reader_peers().items()}
        queued = self.conn.execute("SELECT id, person_id FROM reminder_words WHERE state = 'queued' ORDER BY id")
        starts = [self._start(int(row["id"]), peers.get(f"personal:{row['person_id']}")) for row in queued.fetchall()]
        if starts:
            await asyncio.gather(*starts)  # side by side: one slow launch delays no other message
        if self.running():
            await self._delete_sessions()

    async def _delete_sessions(self) -> None:
        """Each ended message's session, once its turn is over (or surely over), while the host runs; a failed delete
        waits, longer each time."""
        now = self.clock()
        ended = self.conn.execute(
            "SELECT id, host_message_id FROM reminder_words WHERE state IN ('said', 'fallback', 'dropped') "
            "AND host_message_id IS NOT NULL AND session_gone = 0 AND (turn_over = 1 OR ended_at <= ?)",
            (now - SESSION_GRACE_SECONDS,),
        ).fetchall()
        for row in ended:
            words = int(row["id"])
            if self._retry.get(words, (0.0, 0.0))[0] > now:
                continue
            if await self.delete_session(self.key(int(row["host_message_id"]))):
                self.conn.execute("UPDATE reminder_words SET session_gone = 1 WHERE id = ?", (words,))
                self.queue.retire(int(row["host_message_id"]))
                self._retry.pop(words, None)
            else:
                wait = min(self._retry.get(words, (0.0, DELETE_WAIT_SECONDS / 2))[1] * 2, DELETE_WAIT_MAX_SECONDS)
                self._retry[words] = (self.clock() + wait, wait)  # from now: the delete itself may have taken long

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
