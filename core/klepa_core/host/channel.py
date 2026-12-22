"""Channel mode (v3 phase 1b, design §6): OpenClaw polls the family bot, and holds its token only while Core says.

OpenClaw reads the family bot's real token from a file (`channels.telegram.tokenFile`), and with the file missing its
Telegram channel stays stopped while the gateway runs (spike round 4, #23). So the file is the gate on the channel:

- every exec of the gateway first deletes it (the launcher in gateway.plist_for), and so does Core's own start;
- Core writes it, mode 0600, only once the plugin's heartbeat is fresh and the start gate has passed, then calls
  `channels.start`;
- when the heartbeat goes stale, or the gate is lost in any way, Core deletes it first, then calls `channels.stop`, and
  checks with `channels.status` that the channel stopped. A stop it cannot confirm is the supervisor's to force, by
  stopping the gateway.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any, Protocol

from ..durable import write_new_atomically
from ..keys import ensure_private_dir
from . import gatewaycall

CHANNEL = "telegram"
STOP_WAIT_SECONDS = 10.0  # how long a stopped channel may take to say so before the gateway is stopped instead
STATUS_EVERY_SECONDS = 0.5
CALL_SECONDS = 20.0  # one call while closing: each starts Node, which takes seconds on a busy Mac

Rpc = Callable[[str, dict[str, object]], Awaitable[Mapping[str, object]]]


class _Events(Protocol):
    def log(self, kind: str, data: dict[str, Any] | None = None) -> None: ...


def channel_running(answer: Mapping[str, object]) -> bool:
    """Whether a `channels.status` answer shows any Telegram account running. Anything unreadable is not running."""
    accounts = answer.get("channelAccounts")
    found = accounts.get(CHANNEL) if isinstance(accounts, Mapping) else None
    return isinstance(found, list) and any(isinstance(a, Mapping) and a.get("running") is True for a in found)


class ChannelGate:
    def __init__(
        self,
        token_source: Path,
        token_file: Path,
        rpc: Rpc,
        events: _Events,
        *,
        mono: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
        stop_wait: float = STOP_WAIT_SECONDS,
        call_seconds: float = CALL_SECONDS,
    ) -> None:
        self.token_source = token_source
        self.token_file = token_file
        self.rpc = rpc
        self.events = events
        self.mono = mono
        self.sleep = sleep
        self.stop_wait = stop_wait
        self.call_seconds = call_seconds
        self.is_open = False
        # #322: the channel is closed for sure (a confirmed stop, or no gateway): Core may peek at the updates. A peek
        # holds the lock while it asks Telegram, and `open` takes it first, so the two never overlap.
        self.quiet = False
        self.lock = asyncio.Lock()

    def scrub(self) -> None:
        """Delete the token file, whoever left it."""
        self.token_file.unlink(missing_ok=True)

    async def open(self) -> bool:
        """Give OpenClaw the token and start its channel. False, with no token left behind, when the start failed."""
        async with self.lock:  # no peek runs from here on (#322)
            self.quiet = False
        self.scrub()
        ensure_private_dir(self.token_file.parent)
        token = self.token_source.read_bytes()
        write_new_atomically(self.token_file.parent, self.token_file.name, token, mode=0o600)
        try:
            await self.rpc("channels.start", {"channel": CHANNEL})
        except Exception as exc:  # the call may have failed after the gateway started the channel: it is stopped
            self.events.log("channel_start_failed", gatewaycall.failure(exc))
            self.is_open = not await self.close()  # still open, as far as Core knows, until a stop is confirmed
            return False
        self.is_open = True
        self.events.log("channel_opened", None)
        return True

    async def running(self) -> bool | None:
        """Whether the channel runs now; None when the gateway does not answer."""
        return await self._running(None)

    async def _running(self, within: float | None) -> bool | None:
        try:
            async with asyncio.timeout(within):
                return channel_running(await self.rpc("channels.status", {"channel": CHANNEL}))
        except Exception:
            return None

    async def close(self) -> bool:
        """Take the token away and stop the channel. True once `channels.status` shows it stopped within the wait. Each
        call has a bound of its own, so a gateway that hangs is stopped in under a minute, not in two (#280)."""
        self.scrub()
        self.is_open = False
        self.quiet = False
        answered = False
        with contextlib.suppress(Exception):  # the status below decides
            async with asyncio.timeout(self.call_seconds):
                await self.rpc("channels.stop", {"channel": CHANNEL})
                answered = True
        deadline, looks = self.mono() + self.stop_wait, 0
        while True:
            running, looks = await self._running(self.call_seconds), looks + 1
            if running is False:
                self.quiet = True
                self.events.log("channel_closed", None)
                return True
            # a gateway that answers, however slowly, is looked at twice; one that does not, once
            if self.mono() >= deadline and (looks > 1 or not (answered or running)):
                self.events.log("channel_stop_unconfirmed", None)
                return False
            await self.sleep(STATUS_EVERY_SECONDS)
