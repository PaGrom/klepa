"""After a forget the member's talk begins anew (#627; docs/architecture.md: Forgetting a thing).

The words are still in OpenClaw's session: the model may bring the thing up, and a memory flush may note it once more.
So once the notes are clean, Core asks the gateway to reset the chat's session and each topic's, at the chat's next
quiet hour. A reset carries nothing over, and the conversation stays on the disk. Then the reader looks through the
notes a second time.

OpenClaw ends a session's running work when it resets it, so that chat's messages wait meanwhile, as every chat's do
after a restore. What waited is started before the chat goes on, so nothing written later passes it. A member who was
away when something was forgotten finds their old talk: theirs is reset before anything of theirs is served.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import TYPE_CHECKING

from ..aio import sleep_or_stop
from ..events import EventLog
from .ledger import LOOKBACK_SECONDS
from .sessions import RESET_SECONDS, chat_keys

if TYPE_CHECKING:
    from ..alerts import Alerts
    from ..forgetting import Forgetting

log = logging.getLogger(__name__)

QUIET_SECONDS = 3600.0  # since the chat's last message; and until the next try after a failed one
CALL_SECONDS = float(RESET_SECONDS)  # a reset that took this long was given up, and may still come
HOLD_SECONDS = 60.0  # past this nobody waits for one session's reset
TICK_SECONDS = 30.0  # also between the tries for a member who came back, who waits
ALERT_AFTER = 5  # failed tries for them before the owner is told

Reset = Callable[[str], Awaitable[bool]]


class ForgetReset:
    """`chats`: each agent's private chat and its session's key; `listed`: every session of the gateway, None when it
    does not say; `reset`: one session begun anew; `busy`: whether a memory flush of the agent runs; `boot`: the
    gateway's now; `release`: starts the first of a chat's messages that waited, True when there was one; `keep`: a
    chat's messages wait on, and none of them grows too old for an answer."""

    def __init__(
        self,
        forgetting: Forgetting,
        chats: Mapping[str, tuple[int, str]],
        listed: Callable[[], Awaitable[Sequence[str] | None]],
        reset: Reset,
        events: EventLog,
        *,
        ready: Callable[[], bool],
        busy: Callable[[str], bool] = lambda agent: False,
        boot: Callable[[], str | None] = lambda: None,
        release: Callable[[int], Awaitable[bool]] | None = None,
        keep: Callable[[int], object] = lambda chat: None,
        alerts: Alerts | None = None,
        wake: Callable[[], None] = lambda: None,
        clock: Callable[[], float] = time.time,
        mono: Callable[[], float] = time.monotonic,
    ) -> None:
        self.forgetting = forgetting
        self.conn = forgetting.conn
        self.chats = chats
        self.agents = {chat: agent for agent, (chat, _) in chats.items()}
        self.listed = listed
        self.reset = reset
        self.events = events
        self.ready = ready
        self.busy = busy
        self.boot = boot
        self.release = release
        self.keep = keep
        self.alerts = alerts
        self.wake = wake
        self.clock = clock
        self.mono = mono
        self.lock = asyncio.Lock()  # one reset or forget of a session at a time, whoever asks for it
        self._held: dict[int, float] = {}  # a chat whose session is reset now: until when it waits (monotonic)
        self._kept = {agent for agent in chats if forgetting.away(agent)}  # held since they came back: to be let go
        self._again: dict[str, float] = {}  # agent: when a failed reset is tried again
        self._failures: dict[str, int] = {}  # agent: failed tries in a row

    def holds(self, chat: int) -> bool:
        """Whether that chat's messages wait: while a session of it is reset, and from Core's start on for a member who
        was away, until their talk began anew and what waited is on its way."""
        return self.mono() < self._held.get(chat, 0.0) or self.agents.get(chat) in self._kept

    async def tick(self) -> None:
        for agent in self._kept:  # also while the gateway is away
            self.keep(self.chats[agent][0])
        for agent, (chat, base) in self.chats.items():
            if not self.ready():
                return
            if agent in self._kept or (
                self.clock() >= self._again.get(agent, 0.0)
                and self.forgetting.owes_reset(agent)
                and self._quiet(agent, chat)
            ):
                async with self.lock:
                    await self._begin_anew(agent, chat, base)

    async def _begin_anew(self, agent: str, chat: int, base: str) -> None:
        listed = await self.listed()  # slow, so before the last look at the chat
        rows = self.forgetting.owes_reset(agent)
        for key in chat_keys(listed, base) if listed is not None else ():
            # in one step with the hold: no message comes between. One that came goes first: it waited for one session
            if not self._due(agent, chat):
                break
            if not await self._alone(chat, self.reset, key, more=agent in self._kept):
                listed = None
                break
        else:
            if listed is not None:
                self._again.pop(agent, None)
                self._failures.pop(agent, None)
                self._begun(agent, rows)
        if listed is None:
            self._failed(agent)
        if agent in self._kept and not self.forgetting.away(agent):  # begun anew, or the forget was undone
            await self._let_go(chat)
            self._kept.discard(agent)

    def _due(self, agent: str, chat: int) -> bool:
        """Still: a forget may be undone, and a message come, while another session is reset."""
        return self.forgetting.away(agent) or (bool(self.forgetting.owes_reset(agent)) and self._quiet(agent, chat))

    async def _alone(self, chat: int, reset: Reset, key: str, *, more: bool = False) -> bool:
        """One reset while the chat waits; then what waited goes, unless there is `more` to wait for."""
        began = self.mono()
        self._held[chat] = began + HOLD_SECONDS
        late = False
        try:
            done = await reset(key)
            late = not done and self.mono() - began >= CALL_SECONDS
            if not late and not more:
                await self._let_go(chat)
            return done
        finally:
            if not late:  # else the gateway may still be at it: the minute is waited out
                self._held.pop(chat, None)

    async def _let_go(self, chat: int) -> None:
        """Start what waited, one after another, and only then let the chat go on."""
        try:
            self._held[chat] = self.mono() + HOLD_SECONDS
            while self.release is not None and await self.release(chat):
                self._held[chat] = self.mono() + HOLD_SECONDS
        finally:
            self._held.pop(chat, None)

    def _failed(self, agent: str) -> None:
        self._again[agent] = self.clock() + QUIET_SECONDS
        self._failures[agent] = self._failures.get(agent, 0) + 1
        self.events.log("talk_reset_failed", {"agent": agent})
        if self.alerts is not None and self.forgetting.away(agent) and self._failures[agent] >= ALERT_AFTER:
            self.alerts.raise_("talk_reset_failed")

    def _begun(self, agent: str, rows: Sequence[int]) -> None:
        self.forgetting.begun_anew(agent, rows)
        self.events.log("talk_begun_anew", {"agent": agent})
        self.wake()

    def _quiet(self, agent: str, chat: int) -> bool:
        """The chat's last message is an hour old, nothing of it is answered or still to be, and OpenClaw writes no
        note on that agent. A message nothing answers any more does not count, as in the ledger."""
        now = self.clock()
        if self.busy(agent) or self._live(chat):
            return False
        came = "MAX(m.created_at, COALESCE(m.spooled_at, 0))"
        found = self.conn.execute(
            f"SELECT 1 FROM host_message m WHERE m.chat_id = ? AND m.kind IN ('text', 'attachment') AND ({came} > ? "
            f"OR ({came} > ? AND m.answered_at IS NULL AND m.missed_at IS NULL AND m.cancelled_at IS NULL "
            "AND m.joined_to IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM host_run r WHERE r.host_message_id = m.id AND r.succeeded = 1))) LIMIT 1",
            (chat, now - QUIET_SECONDS, now - LOOKBACK_SECONDS),
        ).fetchone()
        return found is None

    def _live(self, chat: int) -> bool:
        """A turn of the chat runs; one that died with its gateway does not."""
        boot = self.boot()
        found = self.conn.execute(
            "SELECT 1 FROM host_run WHERE (chat_id = ? OR sender_id = ?) AND ended_at IS NULL AND expires_at > ? "
            "AND (? IS NULL OR boot_id = ?) LIMIT 1",
            (chat, chat, self.clock(), boot, boot),
        ).fetchone()
        return found is not None

    # ---- the other resets, never beside this one -------------------------------------------------------------------
    def put_away(self, forget: Reset) -> Reset:
        """The weekly forget and a restore's, of a chat by its session's key: the talk begins anew with it too."""

        async def one(key: str) -> bool:
            async with self.lock:
                agent = self._agent_of(key)
                if agent is None:
                    return await forget(key)
                chat = self.chats[agent][0]
                if self._live(chat):  # a turn began while this waited
                    return False
                rows = self.forgetting.owes_reset(agent)
                if not await self._alone(chat, forget, key, more=agent in self._kept):
                    return False
                if rows or self.forgetting.away(agent):
                    self._begun(agent, rows)
                return True

        return one

    def alone(self, reset: Reset) -> Reset:
        """The ledger's reset of one session whose run died."""

        async def one(key: str) -> bool:
            async with self.lock:
                agent = self._agent_of(key)
                if agent is None:
                    return await reset(key)
                chat = self.chats[agent][0]
                return not self._live(chat) and await self._alone(chat, reset, key, more=agent in self._kept)

        return one

    def _agent_of(self, key: str) -> str | None:
        return next((agent for agent, (_, base) in self.chats.items() if chat_keys([key], base) == [key]), None)

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.tick()
            except Exception:  # one bad tick must not end Core's other loops
                log.exception("the tick of the talks' resets failed")
            await sleep_or_stop(stop, TICK_SECONDS)
