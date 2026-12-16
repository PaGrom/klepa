"""Channel mode (v3 phase 1b-5): Core starts the turn of a member's files.

OpenClaw sends a photo to the model as an image and inlines a text file whenever a turn runs on a message with files,
and nothing in its config or its hooks stops that (the 1b-5 live capture). So Core takes such a message's files at
dispatch and OpenClaw runs no turn on it (host/intake.py). The files go through v2's gatekeeper into one batch, a
host_message of kind 'attachment', which v2's fake Bot API served once it was ready: read, and looked at for a draft.
Here nothing serves it, so Core starts the person's turn itself, as its replay does (host/replay.py): it registers the
run first, then asks the gateway's agent RPC to run v2's served text of the batch on the person's own session, with
delivery on. The run is admitted, prompted and closed as a replay is.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from collections.abc import Awaitable, Callable
from typing import Any

from ..aio import sleep_or_stop
from ..events import EventLog
from ..journal import InboundJournal
from .queue import HostQueue
from .replay import session_key, thread_of
from .turns import REPLAY_PREFIX, TurnRegistry

log = logging.getLogger(__name__)

TICK_SECONDS = 1.0  # a short reading ends in seconds: the person should not wait for the tick too
BATCH = 10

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

    async def tick(self) -> None:
        boot = self.boot()
        if not self.ready() or boot is None or self.holding():
            return
        # v2's own choice of what is ready and in which order; only batches of files, as nothing else waits here
        for update in self.queue.serve(None, BATCH, lambda _id, kind: kind == "attachment"):
            row = self.conn.execute(
                "SELECT m.* FROM host_update u JOIN host_message m ON m.id = u.host_message_id WHERE u.update_id = ?",
                (update["update_id"],),
            ).fetchone()
            self.conn.execute(
                "UPDATE host_update SET acked_at = ? WHERE update_id = ?", (self.clock(), update["update_id"])
            )
            if row is not None:
                await self._start(row, update["update_id"], str(update["message"].get("text", "")), boot)

    async def _start(self, row: sqlite3.Row, update_id: int, text: str, boot: str) -> None:
        row_id = int(row["id"])
        run_id = f"{REPLAY_PREFIX}{row_id}"
        message = (self.journal.get(int(row["source_update_id"])) or {}).get("message") or {}
        self.turns.preregister(run_id, boot, row_id)
        params = {
            "message": text,
            "sessionKey": session_key(int(row["chat_id"]), thread_of(message)),
            "deliver": True,
            "idempotencyKey": run_id,  # a retry after a lost answer runs it once
        }
        try:
            await self.rpc(params)
        except Exception as exc:  # the gateway refused or did not answer: forgotten, and tried again next tick
            log.warning("a file turn failed to start: %s", type(exc).__name__)  # its text carries a person's files
            self.conn.execute("DELETE FROM host_run WHERE run_id = ? AND prompt_built_at IS NULL", (run_id,))
            self.conn.execute("DELETE FROM host_update WHERE update_id = ?", (update_id,))
            self.events.log("file_turn_failed", {"error": type(exc).__name__})
            return
        self.events.log("file_turn_started", {"chat_id": int(row["chat_id"])})

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.tick()
            except Exception:  # one bad tick must not end Core's other loops
                log.exception("the file turn tick failed")
            await sleep_or_stop(stop, TICK_SECONDS)
