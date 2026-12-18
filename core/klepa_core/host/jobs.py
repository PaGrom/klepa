"""Channel mode (v3 phase 1b-4): Core starts each background unit as a job of the gateway's agent RPC.

In fake_api mode a reading, an extraction, a deadline digest or a Monday summary is a message of a reader peer in its
own fake chat, which the gateway takes from Core's fake Bot API. In channel mode no fake chat exists, so Core hands the
unit's text to the gateway's `agent` RPC itself: on the unit's own session (`agent:main:klepa-job:<id>`), with nothing
delivered, under the run id it registered for the unit first. The run's hooks name no chat and no sender; Core's
registration says whose unit it is (turns.job_person), and the reader deletes the session before the next unit.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

from ..events import EventLog
from .queue import HostQueue
from .turns import JOB_PREFIX, TurnRegistry, job_key

log = logging.getLogger(__name__)

Rpc = Callable[[dict[str, object]], Awaitable[object]]


class JobLauncher:
    """The reader's launch in channel mode: True once the gateway took the unit's job."""

    def __init__(
        self,
        turns: TurnRegistry,
        queue: HostQueue,
        rpc: Rpc,
        boot: Callable[[], str | None],
        events: EventLog,
        *,
        key: Callable[[int], str] = job_key,  # the session: a reminder's words have their own (turns.say_key)
    ) -> None:
        self.turns = turns
        self.queue = queue
        self.rpc = rpc
        self.boot = boot
        self.events = events
        self.key = key

    async def __call__(self, host_message_id: int) -> bool:
        boot = self.boot()
        text = self.queue.background_text(host_message_id)
        if boot is None or not text:  # no gateway boot to register it on, or no unit: never started
            return False
        run_id = f"{JOB_PREFIX}{host_message_id}"
        self.turns.preregister(run_id, boot, host_message_id)  # before the call: its hooks may come before the answer
        params: dict[str, object] = {
            "message": text,
            "sessionKey": self.key(host_message_id),
            "deliver": False,
            "idempotencyKey": run_id,
        }
        try:
            await self.rpc(params)
        except Exception as exc:  # the gateway refused or did not answer: the reader counts it apart
            log.warning("a job's launch failed: %s", type(exc).__name__)  # its text may carry a record's words
            self.turns.ended(run_id)
            self.events.log("job_launch_failed", {"error": type(exc).__name__})
            return False
        self.events.log("job_launched", {})
        return True
