"""Small asyncio helpers shared by Core's loops."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable

from .events import EventLog

MAX_RESTART_PAUSE_SECONDS = 300.0
log = logging.getLogger("klepa_core")


async def sleep_or_stop(stop: asyncio.Event, seconds: float) -> None:
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(stop.wait(), timeout=seconds)


async def wake_or_stop(wake: asyncio.Event, stop: asyncio.Event, seconds: float) -> None:
    """A loop's nap: it ends when there is work (`wake`), when Core stops, or after `seconds` (#71: a nap that did
    not watch the stop made every stop of Core wait for it)."""
    waiters = {asyncio.ensure_future(wake.wait()), asyncio.ensure_future(stop.wait())}
    try:
        await asyncio.wait(waiters, timeout=seconds, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for waiter in waiters:
            waiter.cancel()


async def until_stopped[T](stop: asyncio.Event, awaitable: Awaitable[T], *, grace: float = 0.0) -> T | None:
    """Await `awaitable` unless `stop` is set first; then give it `grace` seconds, cancel it and return None."""
    task = asyncio.ensure_future(awaitable)
    waiter = asyncio.ensure_future(stop.wait())
    try:
        done, _ = await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
        if task not in done and grace:
            done, _ = await asyncio.wait({task}, timeout=grace)
    except asyncio.CancelledError:
        task.cancel()  # the caller was cancelled: nothing it awaited goes on alone (stage 1b's deferred minor)
        raise
    finally:
        waiter.cancel()
    if task in done:
        return task.result()
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await task
    return None


async def keep_running(
    name: str,
    loop: Callable[[asyncio.Event], Awaitable[None]],
    stop: asyncio.Event,
    events: EventLog,
    *,
    first_pause: float = 1.0,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Run a loop that must never take Core down: the service bot, the scheduler, the snapshot copier.

    A failure is logged, and the loop starts again after a pause that doubles up to five minutes.
    Family intake does not run under this: when intake fails, Core stops and launchd starts it again.
    """
    pause = first_pause
    while not stop.is_set():
        started = clock()
        try:
            await loop(stop)
            return
        except Exception as exc:
            if clock() - started >= MAX_RESTART_PAUSE_SECONDS:  # it ran well since: old failures are forgotten
                pause = first_pause
            events.log("loop_failed", {"loop": name, "error": type(exc).__name__})
            log.warning("%s failed with %s; starting it again in %.0f s", name, type(exc).__name__, pause)
            await sleep_or_stop(stop, pause)
            pause = min(pause * 2, MAX_RESTART_PAUSE_SECONDS)
