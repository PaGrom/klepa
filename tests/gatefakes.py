"""The gateway's side of the supervisor, faked: launchd's control of the process and the gate on the bot's token."""

from __future__ import annotations

from typing import Any

from klepa_core.host.supervisor import GatewayUnknown, Supervisor


class FakeControl:
    """Core's control of its own gateway: Core starts it and watches its process, as with launchd."""

    def __init__(self, ready: Any = None, *, start: Any = None) -> None:
        self.answer = ready
        self.start_answer = start
        self.stops = 0
        self.starts = 0
        self.running: str | None = None
        self.login: str | None = None  # host login: "busy" while it runs, "stopped" once it stopped the gateway
        self.up: Any = True  # /startupz says "started"; a slow gateway's says so later

    def login_state(self) -> str | None:
        state = self.login
        if state == "stopped":
            self.login = None  # read once, as the mark is removed
        return state

    async def start(self) -> Any:
        self.starts += 1
        if isinstance(self.start_answer, Exception):
            raise self.start_answer
        if self.start_answer is None and self.running is None:
            self.running = f"process-{self.starts}"
        return self.start_answer

    async def started(self) -> bool:
        return bool(self.up)

    async def ready(self, within: float | None = None) -> Any:
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    async def stop(self) -> None:
        self.stops += 1
        self.running = None

    async def process(self) -> Any:
        if self.running == "unknown":
            raise GatewayUnknown("launchctl print failed")
        return self.running


class FakeChannel:
    """The gate on the family bot's token (host/channel.py), as the supervisor drives it."""

    def __init__(self, *, closes=True):
        self.is_open = False
        self.opens = 0
        self.closes = 0
        self.scrubs = 0
        self.close_answer = closes
        self.open_answer = True
        self.stuck_open = False  # a failed start whose stop nobody confirmed: still open, as far as Core knows
        self.status = True
        self.quiet = False

    def scrub(self):
        self.scrubs += 1

    async def open(self):
        self.opens += 1
        self.is_open = self.open_answer or self.stuck_open
        return self.open_answer

    async def close(self):
        self.closes += 1
        self.is_open = False
        return self.close_answer

    async def running(self):
        return self.status


def supervisor_of(conn: Any, queue: Any, events: Any, **options: Any) -> Supervisor:
    """A supervisor whose gateway is faked, for tests of what is around it."""
    return Supervisor(conn, queue, events, control=FakeControl(), channel=FakeChannel(), **options)
