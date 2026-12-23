"""#815: a conversation the model's provider refuses is begun anew, and the message that failed gets its answer.

The provider reads the whole conversation with each request. When it refuses the request itself (an id of a tool call it
does not take, a part it cannot read), what it dislikes stands in the history, so every later message of the
conversation is refused too, and nothing in it mends that: only a new beginning does (sessions.begin_anew, the reset of
#766: the text stays in the gateway's store, and what Klepa noted stays findable).

The plugin asks before OpenClaw sends the words of failure (`turn_refused`). Core opens the message again, and while the
conversation begins anew nothing of that chat is started; then the replay, or the file loop, answers the message. So
nobody reads "I could not answer" for it, and does not have to ask again.

A refusal that comes again from the new conversation lies in the message itself, or in what every request carries (the
instruction, the tools). Then the person reads the usual words, and for an hour no conversation is begun anew: a fault
of that kind must not cost everybody theirs.
"""

from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
import time
from collections.abc import Awaitable, Callable

from ..alerts import Alerts
from ..events import EventLog
from .agents import Agents
from .turns import AGAIN, REPLAY_PREFIX, TurnRegistry

log = logging.getLogger(__name__)

NO_USE_SECONDS = 3600.0  # after a new beginning that did not help, or one that failed
TRY_AFTER_SECONDS = (0.0, 3.0, 15.0)  # the refused run may still be ending, and the gateway refuses the reset then
# the provider's word for a request no conversation makes better: a parameter or a model it does not know
_NOT_THE_CONVERSATION = re.compile(r"unsupported|unknown|model|(?:missing|invalid)_(?:parameter|tool|function)", re.I)
_CODE = re.compile(r"[A-Za-z0-9_]{1,64}")


def refusal_code(value: object) -> str:
    """The provider's code of the refusal, never its text."""
    return value if isinstance(value, str) and _CODE.fullmatch(value) else "invalid_request"


class Repairs:
    def __init__(
        self,
        conn: sqlite3.Connection,
        turns: TurnRegistry,
        begin: Callable[[str], Awaitable[bool]],
        events: EventLog,
        *,
        agents: Agents | None = None,
        alerts: Alerts | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
    ) -> None:
        self.conn = conn
        self.turns = turns
        self.begin = begin  # the chat's session and its topics' begin anew: True once done
        self.events = events
        self.agents = agents or turns.agents
        self.alerts = alerts
        self.clock = clock
        self.sleep = sleep
        self.busy: dict[int, asyncio.Task[None]] = {}  # the chats whose conversation begins anew now
        self._begun: dict[int, float] = {}  # chat -> when its conversation was last begun anew
        self._no_use = float("-inf")  # when a new beginning last did not help

    def repairing(self, chat_id: object) -> bool:
        return chat_id in self.busy

    def refused(self, run_id: str, code: str) -> bool:
        """The provider refused the request of this run. True: its message is open again, and an answer comes; False:
        the person reads the words of failure."""
        run = self.conn.execute(
            "SELECT r.registered_at, m.id, m.chat_id, m.kind FROM host_run r JOIN host_message m "
            "ON m.id = r.host_message_id WHERE r.run_id = ? AND m.missed_at IS NULL AND m.cancelled_at IS NULL",
            (run_id,),
        ).fetchone()
        if run is None or run["kind"] not in ("text", "attachment") or run_id.endswith(AGAIN):
            return False  # no message of a person's, or its second run already
        chat, now = int(run["chat_id"]), self.clock()
        if chat not in self.busy:
            begun = self._begun.get(chat)
            if begun is not None and float(run["registered_at"]) >= begun and now - begun < NO_USE_SECONDS:
                self._no_use = now  # refused by the new conversation too
                self.events.log("conversation_repair_no_use", {"code": code})
                return False
            if begun is None or float(run["registered_at"]) >= begun:  # else it ran in the one before: only once more
                if now - self._no_use < NO_USE_SECONDS or _NOT_THE_CONVERSATION.search(code) is not None:
                    return False
                self.busy[chat] = asyncio.get_running_loop().create_task(self._repair(chat, code))
        # its request got as far as the provider: what the model was told of the message is known (`Replay._model_saw`)
        self.conn.execute(
            "UPDATE host_run SET reached_model_at = COALESCE(reached_model_at, ?) WHERE run_id = ?", (now, run_id)
        )
        self.turns.reopen(run_id)
        if run_id.startswith(REPLAY_PREFIX):  # Core's own run of it: its second one follows (`Replay`, `FileTurns`)
            self.conn.execute("UPDATE host_message SET replayed_at = NULL WHERE id = ?", (run["id"],))
        return True

    async def _repair(self, chat: int, code: str) -> None:
        done = False
        try:
            for wait in TRY_AFTER_SECONDS:
                await self.sleep(wait)
                if done := await self.begin(self.agents.person_key(chat)):
                    break
        except Exception:
            log.exception("beginning a refused conversation anew failed")
        finally:
            if done:
                self._begun[chat] = self.clock()
            else:  # its messages run in the old one and are refused: their people read so then
                self._no_use = self.clock()
            self.events.log("conversation_repaired", {"ok": done, "code": code})
            if done and self.alerts is not None:
                self.alerts.raise_("host_conversation_begun_anew", reason=code)
            self.busy.pop(chat, None)

    async def stop(self) -> None:
        tasks = list(self.busy.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
