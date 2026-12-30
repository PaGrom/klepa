"""What keeps the rounds going (#638): the clock queues those that are due, and what a look found goes out."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

from ..aio import sleep_or_stop
from .clock import Clock
from .forget import Forgotten
from .people import People
from .send import Sending

TICK_SECONDS = 30.0


async def keep(
    clock: Clock, sending: Sending, people: People, forgetting: Forgotten, wake: Callable[[], None], stop: asyncio.Event
) -> None:
    """`wake`: the reader's, whose units the looks are. A find goes first, for no look begins while one waits. What
    fails in one part keeps nobody from the others; it is tried again at the next tick."""
    while not stop.is_set():
        for part in (people.tell_restored, forgetting.sweep):
            try:
                part()
            except Exception as failed:
                sending.events.log("rounds_failed", {"part": part.__name__, "error": type(failed).__name__})
        sending.send_pending()
        if await clock.tick():
            wake()
        await sleep_or_stop(stop, TICK_SECONDS)
