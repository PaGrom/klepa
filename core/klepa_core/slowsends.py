"""Times when Telegram is slow to take the family bot's messages (#999): seen in the event log and on the status card.

Telegram may refuse a send for now ("too many requests"), or hold the call for half a minute and more. Nothing is lost
by it, but an answer or a reminder comes late, and the person sees nothing. Two kinds of sends are watched: Core's own
(gatekeeper/outbox.py), and an answer OpenClaw was given to send and has not reported yet (host/adapter.py).

A message Telegram took and brings to nobody for a while cannot be seen from here.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass

from .aio import sleep_or_stop
from .events import EventLog

LOOK_SECONDS = 5.0
LATE_SECONDS = 60.0  # a send that takes longer is slow; and so long a slow time lasts before the card says it
FORGET_SECONDS = 600.0  # no news of a send, or of the slow time: OpenClaw gives an answer up after five minutes


@dataclass
class _Send:
    since: float
    news: float
    late: bool  # whether its time counts: an upload may well take minutes
    refused: bool = False


class SlowSends:
    def __init__(self, events: EventLog, *, clock: Callable[[], float] = time.monotonic) -> None:
        self.events = events
        self.clock = clock
        self.shown = False  # whether the card says it
        self.changed: Callable[[], object] | None = None  # the card is to be written anew
        self._sends: dict[str, _Send] = {}
        self._since: float | None = None  # the slow time began
        self._seen_at = 0.0  # the last sign of it
        self._through_at: float | None = None  # the last send Telegram took

    def began(self, key: str, *, late: bool = True) -> None:
        """A send starts, or is tried again."""
        now = self.clock()
        self._sends.setdefault(key, _Send(now, now, late)).news = now

    def refused(self, key: str) -> None:
        """Telegram said to wait; it is tried again."""
        if (send := self._sends.get(key)) is not None:
            send.refused, send.news = True, self.clock()

    def ended(self, key: str, *, through: bool) -> None:
        """It is over: Telegram took it, or it failed in some other way, which is no sign of a recovery."""
        self.look()  # a slow one that ends between two looks counts too
        if self._sends.pop(key, None) is not None and through:
            self._through_at = self.clock()

    def look(self) -> None:
        now = self.clock()
        self._sends = {key: send for key, send in self._sends.items() if now - send.news <= FORGET_SECONDS}
        held = now - LATE_SECONDS
        slow = [send for send in self._sends.values() if send.refused or (send.late and send.since <= held)]
        if slow:
            self._seen_at, self._through_at = now, None
            if self._since is None:
                self._since = min(send.since for send in slow)
                why = "refused" if any(send.refused for send in slow) else "late"
                self.events.log("telegram_slow", {"why": why})
        elif self._since is not None and (self._through_at is not None or now - self._seen_at > FORGET_SECONDS):
            self.events.log("telegram_slow_over", {"seconds": round(now - self._since)})
            self._since = None
        shown = self._since is not None and now - self._since >= LATE_SECONDS
        if shown != self.shown:
            self.shown = shown
            if self.changed is not None:
                self.changed()

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            self.look()
            await sleep_or_stop(stop, LOOK_SECONDS)
