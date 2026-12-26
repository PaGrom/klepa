"""Core starts each background unit as a job of the gateway's agent RPC (v3 phase 1b-4).

A unit (a reading, an extraction, a filing, a Monday summary…) is a message of its space's reader peer in Core's queue.
Core hands its text to the gateway's `agent` RPC: on the unit's own session (`agent:main:klepa-job:<id>`), with nothing
delivered, under the run id it registered for the unit first. The run's hooks name no chat and no sender; Core's
registration says whose unit it is (turns.job_person), and the reader deletes the session before the next unit.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

from ..events import EventLog
from . import gatewaycall
from .queue import HostQueue
from .turns import JOB_PREFIX, TurnRegistry, job_key

log = logging.getLogger(__name__)

Rpc = Callable[[dict[str, object]], Awaitable[object]]
JOB_SECONDS = 900.0  # Core gives up on a job then
# the gateway ends one before that (its own default is two days): Core waits two minutes for another attempt after the
# end it hears of (adapter.ATTEMPT_SECONDS), and only then is the timeout the job's outcome
RUN_SECONDS = 750


class JobLauncher:
    """The reader's launch: True once the gateway took the unit's job, False when it refused it, None when Core did not
    ask: no gateway runs, or the unit is gone."""

    def __init__(
        self,
        turns: TurnRegistry,
        queue: HostQueue,
        rpc: Rpc,
        boot: Callable[[], str | None],
        events: EventLog,
        *,
        key: Callable[[int], str] = job_key,  # the session: a reminder's words have their own (turns.say_key)
        seconds: int = RUN_SECONDS,
    ) -> None:
        self.turns = turns
        self.queue = queue
        self.rpc = rpc
        self.boot = boot
        self.events = events
        self.key = key
        self.seconds = seconds

    async def __call__(self, host_message_id: int) -> bool | None:
        boot = self.boot()
        text = self.queue.background_text(host_message_id)
        if boot is None or not text:  # no gateway boot to register it on, or no unit: never started
            return None
        run_id = f"{JOB_PREFIX}{host_message_id}"
        self.turns.preregister(run_id, boot, host_message_id)  # before the call: its hooks may come before the answer
        params: dict[str, object] = {
            "message": text,
            "sessionKey": self.key(host_message_id),
            "deliver": False,
            "timeout": self.seconds,
            "idempotencyKey": run_id,
        }
        try:
            await self.rpc(params)
        except Exception as exc:  # the gateway refused or did not answer: the reader counts it apart
            log.warning("a job's launch failed: %s", type(exc).__name__)  # its text may carry a record's words
            self.turns.ended(run_id)
            self.events.log("job_launch_failed", gatewaycall.failure(exc))
            return False
        self.events.log("job_launched", {})
        return True
