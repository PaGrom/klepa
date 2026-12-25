"""Core starts the turn of a member's files (v3 phase 1b-5).

OpenClaw sends a photo to the model as an image and inlines a text file whenever a turn runs on a message with files,
and nothing in its config or its hooks stops that (the 1b-5 live capture). So Core takes such a message's files at
dispatch and OpenClaw runs no turn on it (host/intake.py). The files go through the gatekeeper into one batch, a
host_message of kind 'attachment'. Once it is ready (read, and looked at for a draft) Core starts the person's turn
itself, as its replay does (host/replay.py): it registers the run first, then asks the gateway's agent RPC to run the
batch's text on the person's own session, with delivery on. The run is admitted, prompted and closed as a replay is.

A turn with no answer the person got (blocked by a pause, refused, its reply never sent, or dead with its gateway) is
started once more, under a key of its own; one whose start's call failed, under the same key, unless its run came
after all. After that the ledger tells the person, ten minutes after the second start, as for a text (the final
review of 1b-5, C1, and its re-review, N2).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3
import time
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, tzinfo
from typing import Any

from ..aio import sleep_or_stop
from ..events import EventLog
from ..journal import InboundJournal, is_press, message_of, thread_of
from ..topics import kept_thread, tab_of
from . import gatewaycall
from .intake import JOIN_SECONDS
from .ledger import LOOKBACK_SECONDS
from .queue import PART_STRIDE, HostQueue, late
from .replay import ENDED_GRACE_SECONDS, REPORT_SECONDS, RESUME_WINDOW_SECONDS, turn_params
from .turns import AGAIN, REPLAY_PREFIX, TurnRegistry

log = logging.getLogger(__name__)

TICK_SECONDS = 1.0  # a short reading ends in seconds: the person should not wait for the tick too

Rpc = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


class FileTurns:
    def __init__(
        self,
        conn: sqlite3.Connection,
        queue: HostQueue,
        turns: TurnRegistry,
        journal: InboundJournal,
        rpc: Rpc,
        events: EventLog,
        ready: Callable[[], bool],
        boot: Callable[[], str | None],
        *,
        holding: Callable[[], bool] = lambda: False,
        clock: Callable[[], float] = time.time,
        mono: Callable[[], float] = time.monotonic,
        zone: tzinfo = UTC,
    ) -> None:
        self.conn = conn
        self.queue = queue
        self.turns = turns
        self.journal = journal
        self.rpc = rpc
        self.events = events
        self.ready = ready  # the gateway runs with its channel open
        self.boot = boot
        self.holding = holding  # the owner paused Klepa: the files are kept, and their turn waits for Resume
        self.clock = clock
        self.mono = mono
        self.zone = zone
        self.release: Callable[[int], Awaitable[bool]] | None = None  # the replay runs a held text now (Replay.press)
        self.place: Callable[[int, int | None], Awaitable[int | None]] | None = None  # Replay.place
        # the text is a comment on a file behind it (ChannelIntake.is_comment)
        self.sweep_old: Callable[[float], object] | None = None  # what is too old for an answer goes first (Skipped)
        self.is_comment: Callable[[sqlite3.Row], bool] = lambda row: False
        # another file between this one and the text still waits (ChannelIntake.waits_for_later_file)
        self.later_file: Callable[[sqlite3.Row, int], bool] = lambda row, file: False
        self.starting: set[int] = set()  # the chats whose files' turn is being started: a text of theirs waits for it
        self.waits: Callable[[sqlite3.Row], bool] = lambda row: (
            False
        )  # for another file (ChannelIntake.waits_for_files)
        self._ready_since: tuple[str, float] | None = None  # the boot, and when it became ready (monotonic)
        self._started = clock()
        self._refused: set[str] = set()  # runs whose start's call failed, though the gateway may have taken them

    async def tick(self) -> None:
        boot = self.boot()
        if not self.ready() or boot is None:
            self._ready_since = None
            return
        if self._ready_since is None or self._ready_since[0] != boot:
            self._ready_since = (boot, self.mono())
        if self.holding() or self.queue.held(None):
            return
        if self.sweep_old is not None:
            self.sweep_old(self.clock())
        held: set[int] = set()  # chats passed over in this tick: a hold that ends meanwhile lets no later file pass
        for row in self._waiting():
            if self._gone(row) or self._held_back(row, held):
                continue  # cancelled while the one before it was started, or its talk begins anew just now (#627)
            with self._starting(row):
                self._join_held(row)
                message = self.queue.issue(row)
                if message is None:  # the batch is gone: the texts held for it go on alone (M1)
                    self.conn.execute("UPDATE host_message SET joined_to = NULL WHERE joined_to = ?", (row["id"],))
                elif await self._start(row, f"{REPLAY_PREFIX}{int(row['id'])}", message, boot):
                    await self._release_held(row)
        window_over = self.mono() - self._ready_since[1] >= RESUME_WINDOW_SECONDS
        for row in self._unanswered(boot, window_over):
            if self._held_back(row, held):
                continue
            first = f"{REPLAY_PREFIX}{int(row['id'])}"
            run_id = f"{first}{AGAIN}"
            if first in self._refused:  # its start's call failed: the gateway may have taken it all the same
                self._refused.discard(first)
                took = self.conn.execute(
                    "SELECT 1 FROM host_run WHERE run_id = ? AND prompt_built_at IS NOT NULL", (first,)
                ).fetchone()
                if took is None:
                    self.conn.execute("DELETE FROM host_run WHERE run_id = ?", (first,))
                    run_id = first  # under the same key: the gateway runs it once whatever became of the first call
                elif self.turns.revive(first):  # it did: the run is the turn, live again (re-review of 1b-5, N2)
                    with self._starting(row):
                        await self._release_held(row)
                    continue
            self.conn.execute("UPDATE host_message SET replayed_at = ? WHERE id = ?", (self.clock(), row["id"]))
            message = self.queue.message_of(row)
            if message is not None:
                with self._starting(row):
                    if await self._start(row, run_id, message, boot):
                        await self._release_held(row)

    def _held_back(self, row: sqlite3.Row, held: set[int]) -> bool:
        chat = int(row["chat_id"])
        if self.queue.held(chat):
            held.add(chat)
        return chat in held

    def _waiting(self) -> list[sqlite3.Row]:
        """The batches whose turn may start now, oldest first: a chat's later batch waits for its earlier one. Never
        behind a text, which OpenClaw has (the final review of 1b-5, I2)."""
        rows = self.conn.execute(
            "SELECT m.* FROM host_message m WHERE m.kind = 'attachment' AND m.answered_at IS NULL "
            "AND m.joined_to IS NULL AND m.cancelled_at IS NULL AND m.missed_at IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM host_update u WHERE u.host_message_id = m.id) ORDER BY m.id"
        ).fetchall()
        behind: set[int] = set()
        due = []
        for row in rows:
            chat = int(row["chat_id"])
            if chat in behind or not self.queue.ready(row):
                behind.add(chat)
                continue
            due.append(row)
        return due

    def _join_held(self, batch: sqlite3.Row) -> None:
        """#342: the texts its sender wrote after the files in that chat and topic, which Core kept off OpenClaw while
        the files were read (ChannelIntake.waits_for_files), go with the files' turn, after them; and before them the
        comment they were sent with (#728). Words after two files go with the second, also when the first one's turn
        starts late (#733)."""
        thread, file = self.intake_thread(batch), int(batch["message_id"]) % PART_STRIDE
        held = [
            int(row["id"])
            for row in self.conn.execute(
                "SELECT m.* FROM host_message m WHERE m.kind = 'text' AND m.chat_id = ? AND m.sender_id = ? "
                "AND (m.message_id > ? OR m.date BETWEEN ? AND ?) "
                "AND m.spooled_at IS NOT NULL AND m.answered_at IS NULL AND m.missed_at IS NULL "
                "AND m.cancelled_at IS NULL AND m.joined_to IS NULL "
                "AND NOT EXISTS (SELECT 1 FROM host_run r WHERE r.host_message_id = m.id) "
                "AND NOT EXISTS (SELECT 1 FROM host_update u WHERE u.host_message_id = m.id) ORDER BY m.message_id",
                (
                    batch["chat_id"],
                    batch["sender_id"],
                    file,
                    int(batch["date"]) - JOIN_SECONDS,
                    batch["date"],
                ),
            )
            if self.intake_thread(row) == thread
            and not is_press(self.journal.get(int(row["source_update_id"])))  # it answers another question (#385)
            # the words before another file go with that one
            and (int(row["message_id"]) < file or not (self.is_comment(row) or self.later_file(row, file)))
        ]
        self.conn.executemany("UPDATE host_message SET joined_to = ? WHERE id = ?", [(batch["id"], i) for i in held])

    @contextlib.contextmanager
    def _starting(self, batch: sqlite3.Row) -> Iterator[None]:
        """The files' turn is being started, and right behind it what the person asked meanwhile: a text of that chat
        waits until both are done, or failed."""
        chat = int(batch["chat_id"])
        self.starting.add(chat)
        try:
            yield
        finally:
            self.starting.discard(chat)

    def _gone(self, batch: sqlite3.Row) -> bool:
        row = self.conn.execute("SELECT cancelled_at FROM host_message WHERE id = ?", (batch["id"],)).fetchone()
        return row is None or row[0] is not None

    async def _release_held(self, batch: sqlite3.Row) -> None:
        """#718: what the person asked in the other place of the same conversation while the files were read, or
        anywhere in it while their turn was being started, has a turn of its own, for its answer goes there. It starts
        now, in order: the gateway runs it right behind the files' turn, before anything they write after it. One the
        gateway did not take stops the rest, which the replay takes in order then."""
        released: set[int] = set()
        while self.release is not None:
            row = next((row for row in self._held(batch) if int(row["id"]) not in released), None)
            if row is None:
                return
            released.add(int(row["id"]))
            if not await self.release(int(row["source_update_id"])):
                return

    def _held(self, batch: sqlite3.Row) -> list[sqlite3.Row]:
        rows = self.conn.execute(
            "SELECT m.* FROM host_message m WHERE m.kind = 'text' AND m.chat_id = ? AND m.sender_id = ? "
            "AND m.message_id > ? AND m.spooled_at IS NOT NULL AND m.answered_at IS NULL AND m.missed_at IS NULL "
            "AND m.cancelled_at IS NULL AND m.joined_to IS NULL AND m.replayed_at IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM host_run r WHERE r.host_message_id = m.id) "
            "AND NOT EXISTS (SELECT 1 FROM host_update u WHERE u.host_message_id = m.id) ORDER BY m.message_id",
            (batch["chat_id"], batch["sender_id"], int(batch["message_id"]) % PART_STRIDE),
        ).fetchall()
        return [row for row in rows if self.of_one_talk(batch, row) and not self.waits(row)]

    def of_one_talk(self, one: sqlite3.Row, other: sqlite3.Row) -> bool:
        """Both are of one conversation: Klepa's tab and the chat itself are (#718)."""
        tab = tab_of(self.journal.conn, int(one["chat_id"]))
        first, second = (None if thread == tab else thread for thread in map(self.intake_thread, (one, other)))
        return first == second

    def intake_thread(self, row: sqlite3.Row) -> int | None:
        thread = thread_of(message_of(self.journal.get(int(row["source_update_id"]))))
        return kept_thread(self.journal.conn, int(row["chat_id"]), thread)

    def _unanswered(self, boot: str, window_over: bool) -> list[sqlite3.Row]:
        """The batches whose turn the person got no answer from, to start once more until the ledger told them lost."""
        now = self.clock()
        return self.conn.execute(
            "SELECT m.* FROM host_message m JOIN host_update u ON u.host_message_id = m.id "
            "WHERE m.kind = 'attachment' AND m.answered_at IS NULL AND m.missed_at IS NULL AND m.cancelled_at IS NULL "
            "AND m.joined_to IS NULL AND m.replayed_at IS NULL AND u.issued_at > ? "
            "AND NOT EXISTS (SELECT 1 FROM host_run r WHERE r.host_message_id = m.id AND r.succeeded = 1) "
            # no live run of this gateway holds it
            "AND NOT EXISTS (SELECT 1 FROM host_run r WHERE r.host_message_id = m.id AND r.ended_at IS NULL "
            "AND r.expires_at > ? AND r.boot_id = ?) AND ("
            # its run ended with no answer the person got: blocked, refused, failed, or its reply never sent
            "EXISTS (SELECT 1 FROM host_run r WHERE r.host_message_id = m.id AND r.ended_at <= ?) "
            # its run died with the gateway, and OpenClaw did not resume it in time
            "OR (? AND EXISTS (SELECT 1 FROM host_run r WHERE r.host_message_id = m.id AND r.ended_at IS NULL "
            "AND r.boot_id != ? AND r.registered_at > ?)) "
            # Core stopped between its issue and its start
            "OR (u.issued_at <= ? AND NOT EXISTS (SELECT 1 FROM host_run r WHERE r.host_message_id = m.id))) "
            "ORDER BY m.id",
            (now - LOOKBACK_SECONDS, now, boot, now - ENDED_GRACE_SECONDS, int(window_over), boot,
             self._started - REPORT_SECONDS, now - ENDED_GRACE_SECONDS),
        ).fetchall()  # fmt: skip

    async def _start(self, row: sqlite3.Row, run_id: str, message: dict[str, Any], boot: str) -> bool:
        row_id = int(row["id"])
        source = (self.journal.get(int(row["source_update_id"])) or {}).get("message") or {}
        self.turns.preregister(run_id, boot, row_id)
        text = late(str(message.get("text", "")), int(row["date"]), self.clock(), self.zone)
        thread = thread_of(source)
        if self.place is not None:
            thread = await self.place(int(row["chat_id"]), thread)
        params = turn_params(row, thread, self.turns.agents, text, run_id)
        try:
            await self.rpc(params)
        except Exception as exc:  # the gateway refused or did not answer: the run is over, and its row is recovery's
            log.warning("a file turn failed to start: %s", type(exc).__name__)  # its text carries a person's files
            self.turns.give_up(run_id)
            self._refused.add(run_id)
            self.events.log("file_turn_failed", gatewaycall.failure(exc))
            return False
        self.events.log("file_turn_started", {"chat_id": int(row["chat_id"])})
        return True

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.tick()
            except Exception:  # one bad tick must not end Core's other loops
                log.exception("the file turn tick failed")
            await sleep_or_stop(stop, TICK_SECONDS)
