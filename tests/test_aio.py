import asyncio

from klepa_core import db
from klepa_core.aio import keep_running, until_stopped
from klepa_core.events import EventLog


async def test_keep_running_restarts_a_failed_loop_and_logs_each_failure(tmp_path):
    conn = db.connect(tmp_path / "core.db")
    db.migrate(conn)
    events = EventLog(conn)
    stop = asyncio.Event()
    runs = []

    async def flaky(stop_event: asyncio.Event) -> None:
        runs.append(1)
        if len(runs) < 3:
            raise RuntimeError("a bug in a side loop")
        stop_event.set()

    await asyncio.wait_for(keep_running("flaky", flaky, stop, events, first_pause=0.01), 5)
    assert len(runs) == 3
    assert events.kinds().count("loop_failed") == 2


async def test_until_stopped_cancels_the_awaitable_when_stopped():
    stop = asyncio.Event()
    never = asyncio.get_running_loop().create_future()
    stop.set()
    assert await until_stopped(stop, never) is None
    assert never.cancelled()


async def test_a_loop_that_ran_long_before_failing_restarts_after_the_first_pause(tmp_path, monkeypatch):
    """Stage 1b's deferred minor: the doubled pause of old failures is forgotten after a healthy run."""
    from klepa_core import aio

    conn = db.connect(tmp_path / "core.db")
    db.migrate(conn)
    stop = asyncio.Event()
    now = [0.0]
    pauses = []

    async def pause(_stop, seconds):
        pauses.append(seconds)

    monkeypatch.setattr(aio, "sleep_or_stop", pause)
    runs = []

    async def loop(stop_event):
        runs.append(1)
        if len(runs) == 3:
            now[0] += aio.MAX_RESTART_PAUSE_SECONDS + 1  # a healthy stretch, then the next failure
        if len(runs) == 4:
            stop_event.set()
            return
        raise RuntimeError("bug")

    await keep_running("loop", loop, stop, EventLog(conn), first_pause=1.0, clock=lambda: now[0])
    assert pauses == [1.0, 2.0, 1.0]


async def test_until_stopped_cancels_the_awaitable_when_it_is_cancelled():
    """Stage 1b's deferred minor: cancelling the caller must not leave the inner task running."""
    stop = asyncio.Event()
    inner = asyncio.get_running_loop().create_future()
    outer = asyncio.ensure_future(until_stopped(stop, inner))
    await asyncio.sleep(0)
    outer.cancel()
    await asyncio.gather(outer, return_exceptions=True)
    assert inner.cancelled()


async def test_wake_or_stop_returns_on_either_event_or_the_time():
    from klepa_core.aio import wake_or_stop

    loop = asyncio.get_running_loop()
    for which in ("wake", "stop"):
        wake, stop = asyncio.Event(), asyncio.Event()
        loop.call_later(0.02, (wake if which == "wake" else stop).set)
        started = loop.time()
        await wake_or_stop(wake, stop, 5.0)
        assert loop.time() - started < 1.0, which
    started = loop.time()
    await wake_or_stop(asyncio.Event(), asyncio.Event(), 0.05)
    assert 0.04 < loop.time() - started < 1.0
