"""After a forget the member's talk begins anew (#627; docs/architecture.md: Forgetting a thing).

The words are still in OpenClaw's session: the model may bring the thing up, and a memory flush may note it once more.
So once the notes are clean, Core asks the gateway to reset the chat's session and each topic's, at the chat's next
quiet hour. A reset carries nothing over, and the conversation stays on the disk. Then the reader looks through the
notes a second time.

OpenClaw ends a session's running work when it resets it, so that chat's messages wait meanwhile, as every chat's do
after a restore. What waited is started before the chat goes on, so nothing written later passes it. A member who was
away when something was forgotten finds their old talk: theirs is reset before anything of theirs is served.

A session that is not there is not made for this, and nothing waits for it. Only a session's start keeps earlier
messages out of its first prompt, though: the Telegram plugin's cache would bring some back. A session of a chat goes
missing only when Core deletes it, which is written down (`talk_absent`). Once it is there again, and something was
forgotten since, it is reset too, at the next quiet hour.

The plugin looks up the session's start when a message comes, and starts its turn a moment later. A message that came
before a reset was over would bring the earlier ones into the new talk, so Core knows when each chat's last reset ended
(`begun`), and the intake runs such a message itself (#859).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from typing import TYPE_CHECKING

from ..aio import sleep_or_stop
from ..db import transaction
from ..events import EventLog
from .ledger import LOOKBACK_SECONDS, RESET
from .sessions import Begun, NightlyRemake, chat_keys

if TYPE_CHECKING:
    from ..alerts import Alerts
    from ..forgetting import Forgetting

log = logging.getLogger(__name__)

QUIET_SECONDS = 3600.0  # since the chat's last message; and until the next try after a failed one
HOLD_SECONDS = 60.0  # past this nobody waits for one session's reset
RENEW_SECONDS = 20.0  # how often the hold is renewed while a whole chat is reset, which may take longer
AFTER_FAILURE_SECONDS = 30.0  # the gateway may still carry out a call that failed
LEDGER_SECONDS = 300.0  # until the ledger's next try for a session: it asks every half minute, and each try holds
TICK_SECONDS = 30.0  # also between the tries for a member who came back, who waits
ALERT_AFTER = 5  # failed tries for them before the owner is told

Reset = Callable[[str], Awaitable[bool]]
Begin = Callable[[str], Awaitable[Begun]]
Remake = Callable[[str, Collection[str], bool], Awaitable[Begun]]
EXPECTED = "talk_absent_since"  # host_setting: Core's record of deleted sessions began


class ForgetReset:
    """`chats`: each agent's private chat and its session's key; `listed`: every session of the gateway, None when it
    does not say; `reset`: one session begun anew; `busy`: whether a memory flush of the agent runs; `boot`: the
    gateway's now; `release`: starts the first of a chat's messages that waited, True when there was one."""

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
        self.alerts = alerts
        self.wake = wake
        self.clock = clock
        self.mono = mono
        self.lock = asyncio.Lock()  # one reset or forget of a session at a time, whoever asks for it
        # sessions that began anew: a refusal of a run from before is no fault of theirs (host/repair.py)
        self.told: Callable[[Collection[str]], None] = lambda keys: None
        self._held: dict[int, float] = {}  # a chat whose session is reset now: until when it waits (monotonic)
        self._ended: dict[int, float] = {}  # when a chat's last reset was over
        self._kept = {agent for agent in chats if forgetting.away(agent)}  # held since they came back: to be let go
        self._again: dict[str, float] = {}  # agent: when a failed reset is tried again
        self._failures: dict[str, int] = {}  # agent: failed tries in a row
        self._looked: dict[str, float] = {}  # agent: when its missing sessions were last looked for
        self._look_again: dict[str, float] = {}  # agent: when a failed look is made again
        self._refused: dict[str, float] = {}  # session: when the ledger may try it again (monotonic)

    def holds(self, chat: int) -> bool:
        """Whether that chat's messages wait: while a session of it is reset, and from Core's start on for a member who
        was away, until their talk began anew and what waited is on its way."""
        return self.mono() < self._held.get(chat, 0.0) or self.agents.get(chat) in self._kept

    def begun(self, chat: int) -> float | None:
        """When that chat's last reset was over: OpenClaw may have looked up what came before then on the old session.
        A forget's is written down, for the gateway may run on while Core starts again."""
        agent = self.agents.get(chat)
        ends = (self._ended.get(chat), None if agent is None else self.forgetting.last_reset(agent))
        return max((end for end in ends if end is not None), default=None)

    async def tick(self) -> None:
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
        await self._look_for_missing()

    async def _begin_anew(self, agent: str, chat: int, base: str) -> None:
        listed = await self.listed()  # slow, so before the last look at the chat
        rows = self.forgetting.owes_reset(agent)
        keys = chat_keys(listed, base) if listed is not None else []
        for key in keys:
            # in one step with the hold: no message comes between. One that came goes first: it waited for one session
            if not self._due(agent, chat):
                break
            if (await self._alone(chat, self._one(key), more=agent in self._kept)).how == "failed":
                listed = None
                break
        else:
            # with no session there, a message that came meanwhile makes one
            if listed is not None and (keys or self._due(agent, chat)):
                self._again.pop(agent, None)
                self._failures.pop(agent, None)
                self._begun(agent, rows, keys)
        if listed is None:
            self._failed(agent)
        if agent in self._kept and not self.forgetting.away(agent):  # begun anew, or the forget was undone
            await self._let_go(chat)
            self._kept.discard(agent)

    def _due(self, agent: str, chat: int) -> bool:
        """Still: a forget may be undone, and a message come, while another session is reset."""
        return self.forgetting.away(agent) or (bool(self.forgetting.owes_reset(agent)) and self._quiet(agent, chat))

    def _one(self, key: str) -> Callable[[], Awaitable[Begun]]:
        async def one() -> Begun:
            return Begun("reset", (key,)) if await self.reset(key) else Begun("failed")

        return one

    async def _alone(
        self,
        chat: int,
        begin: Callable[[], Awaitable[Begun]],
        *,
        more: bool = False,
        renew: bool = False,
        tell: bool = True,
        after: Callable[[Begun], None] = lambda begun: None,
    ) -> Begun:
        """One reset while the chat waits, and what it means (`after`); then what waited goes, unless there is `more` to
        wait for. `renew`: a call with no limit on the whole."""
        self._held[chat] = self.mono() + HOLD_SECONDS
        begun = Begun("failed")
        try:
            begun = await (self._renewed(chat, begin) if renew else begin())
        finally:
            self._ended[chat] = self.clock()
            if begun.how == "failed":  # the gateway may be at it all the same
                self._held[chat] = self.mono() + AFTER_FAILURE_SECONDS
                self._ended[chat] += AFTER_FAILURE_SECONDS
        if begun.how != "failed":
            # one the ledger still owes these sessions is done with it, or it came right after the talk's first answer
            self.conn.executemany("DELETE FROM host_setting WHERE key = ?", [(RESET + key,) for key in begun.keys])
            if tell:
                self.told(begun.keys)
            after(begun)
            if not more:
                await self._let_go(chat)
            self._held.pop(chat, None)
        return begun

    async def _renewed(self, chat: int, begin: Callable[[], Awaitable[Begun]]) -> Begun:
        call = asyncio.ensure_future(begin())
        try:
            while not (await asyncio.wait({call}, timeout=RENEW_SECONDS))[0]:
                self._held[chat] = self.mono() + HOLD_SECONDS
            return call.result()
        finally:
            call.cancel()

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

    def _begun(self, agent: str, rows: Sequence[int], keys: Collection[str]) -> None:
        self.forgetting.begun_anew(agent, rows, keys)
        self.events.log("talk_begun_anew", {"agent": agent})
        self.wake()

    def _struck(self, agent: str, keys: Collection[str]) -> None:
        if self.forgetting.struck(agent, keys):
            self.wake()

    # ---- sessions that were not there --------------------------------------------------------------------------------
    def expect(self, possible: Mapping[str, Collection[str]]) -> None:
        """At the first start: what was deleted before Core kept a record of it is not known, so every session of each
        agent's that could be missing is written down. The next list strikes off those that are there."""
        with transaction(self.conn):
            known = self.conn.execute(
                "INSERT INTO host_setting(key, value) VALUES (?, ?) ON CONFLICT DO NOTHING RETURNING key",
                (EXPECTED, repr(self.clock())),
            ).fetchone()
            if known is not None:
                for agent, keys in possible.items():
                    self.forgetting.absent(agent, keys)

    async def _look_for_missing(self) -> None:
        """A message makes a missing session. So the gateway is asked only once somebody wrote and the chat is quiet."""
        at = self.clock()  # before any wait: a message that comes during one is looked after the next time
        looks = [agent for agent, (chat, _) in self.chats.items() if self._may_be_back(agent, chat)]
        if not looks or not self.ready():
            return
        async with self.lock:  # the list too: one from before a delete would strike off what is missing now
            listed = await self.listed()
            for agent in looks:
                if listed is None or not await self._reset_missing(agent, chat_keys(listed, self.chats[agent][1])):
                    self._look_again[agent] = self.clock() + QUIET_SECONDS
                    continue
                self._looked[agent] = at
                self._look_again.pop(agent, None)

    def _may_be_back(self, agent: str, chat: int) -> bool:
        if agent in self._kept or not self.forgetting.absentees(agent):
            return False
        if self.clock() < self._look_again.get(agent, 0.0) or not self._quiet(agent, chat):
            return False
        wrote = self.conn.execute(
            "SELECT 1 FROM host_message WHERE chat_id = ? AND created_at >= ? LIMIT 1",
            (chat, self._looked.get(agent, 0.0)),
        ).fetchone()
        return wrote is not None or agent not in self._looked

    async def _reset_missing(self, agent: str, there: Collection[str]) -> bool:
        """Whether every session that was missing and needs a reset had it."""
        chat = self.chats[agent][0]
        for key in self.forgetting.appeared(agent, there):
            if not self._quiet(agent, chat):
                return False
            if not self.forgetting.appeared(agent, [key]):
                continue  # undone while another was reset
            begun = await self._alone(chat, self._one(key), after=lambda begun: self._struck(agent, begun.keys))
            if begun.how == "failed":
                self.events.log("talk_reset_failed", {"agent": agent})
                return False
        return True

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
    def put_away(self, forget: Begin) -> Reset:
        """The weekly forget and a restore's, of a chat by its session's key: the talk begins anew with it too."""

        async def one(key: str) -> bool:
            async with self.lock:
                agent = self._agent_of(key)
                if agent is None:
                    return (await forget(key)).how != "failed"
                return await self._whole(agent, lambda: forget(key))

        return one

    def remade(self, remake: Remake) -> NightlyRemake:
        """The nightly job's delete of the sessions a gateway call made (#766), `made`; with `others` the week is over
        and the rest of the chat is reset. Each is written down before it is deleted, and nothing is once something was
        forgotten. `still`: asked under the lock, in one step with the hold; None when somebody used the chat while this
        waited (#778)."""

        async def one(
            key: str, made: Collection[str], others: bool, still: Callable[[], bool] = lambda: True
        ) -> bool | None:
            async with self.lock:
                if not still():
                    return None
                agent = self._agent_of(key)
                if agent is None:
                    return (await remake(key, made, others)).how != "failed"
                if self.forgetting.keeps(agent):  # since the job looked
                    if not others:
                        return True
                    made = ()
                return await self._whole(agent, lambda: remake(key, made, others), gone=made, all_of_it=others)

        return one

    async def _whole(
        self, agent: str, begin: Callable[[], Awaitable[Begun]], *, gone: Collection[str] = (), all_of_it: bool = True
    ) -> bool:
        chat = self.chats[agent][0]
        if self._live(chat):  # a turn began while this waited
            return False
        rows = self.forgetting.owes_reset(agent)  # before the call: one cleaned during it gets a reset of its own
        self.forgetting.absent(agent, gone)

        def after(begun: Begun) -> None:
            if all_of_it and (rows or self.forgetting.away(agent)):
                self._begun(agent, rows, begun.keys)
            else:
                self._struck(agent, begun.keys)

        return (await self._alone(chat, begin, more=agent in self._kept, renew=True, after=after)).how != "failed"

    def alone(self, reset: Begin) -> Reset:
        """The ledger's reset of one session whose run died."""

        async def one(key: str) -> bool:
            async with self.lock:
                agent = self._agent_of(key)
                if agent is None:
                    return (await reset(key)).how != "failed"
                chat = self.chats[agent][0]
                if self.mono() < self._refused.get(key, 0.0) or self._live(chat):
                    return False
                begun = await self._alone(
                    chat,
                    lambda: reset(key),
                    more=agent in self._kept,
                    after=lambda begun: self._struck(agent, begun.keys),
                )
                if begun.how == "failed":
                    self._refused[key] = self.mono() + LEDGER_SECONDS
                    return False
                self._refused.pop(key, None)
                return True

        return one

    def repaired(self, begin: Begin) -> Reset:
        """The reset of one session the model's provider refuses (#815). It is asked for right after the refused turn,
        and again soon when it fails, so unlike the ledger's it does not wait for a chat with no turn. The talk is not
        begun anew with it: what a forget still owes the chat stays owed."""

        async def one(key: str) -> bool:
            async with self.lock:
                agent = self._agent_of(key)
                if agent is None:
                    return (await begin(key)).how != "failed"
                begun = await self._alone(
                    self.chats[agent][0],
                    lambda: begin(key),
                    more=agent in self._kept,
                    tell=False,
                    after=lambda begun: self._struck(agent, begun.keys),
                )
                return begun.how != "failed"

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
