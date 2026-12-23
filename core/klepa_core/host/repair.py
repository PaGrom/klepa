"""#815: a conversation the model's provider refuses is begun anew, and the message that failed gets its answer.

The provider reads the whole conversation with each request. When it refuses the request itself (an id of a tool call it
does not take, a part it cannot read), what it dislikes stands in the history, so every later message of the
conversation is refused too, and nothing in it mends that: only a new beginning does (sessions.begin_anew, the reset of
#766: the text stays in the gateway's store, and what Klepa noted stays findable).

The plugin asks before OpenClaw sends the words of failure (`turn_refused`). Core opens the message again, and while the
conversation begins anew nothing of that chat is started; then the replay, or the file loop, answers the message. So
nobody reads "I could not answer" for it, and does not have to ask again.

When the message is refused by the new conversation too, the fault is in the message itself, which now stands in the
history again: its person reads the words of failure, and the conversation is begun anew once more, without it. Refused
after that as well, the fault is in what every request carries (the instruction, the tools), and no new beginning helps:
nothing is begun anew, for anybody, until an answer succeeds or an hour is over.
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
from .turns import AGAIN, REPLAY_PREFIX, TurnRegistry

log = logging.getLogger(__name__)

NO_USE_SECONDS = 3600.0  # after new beginnings that did not help, or one that failed
KEEP_ANSWERS = 50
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
        begin: Callable[[sqlite3.Row], Awaitable[bool]],
        events: EventLog,
        *,
        alerts: Alerts | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
    ) -> None:
        self.conn = conn
        self.turns = turns
        self.begin = begin  # the session a message's runs are on begins anew: True once done
        self.events = events
        self.alerts = alerts
        self.clock = clock
        self.sleep = sleep
        self.busy: dict[int, asyncio.Task[None]] = {}  # the chats whose conversation begins anew now
        self._begun: dict[int, float] = {}  # chat -> when its conversation was last begun anew
        self._in_vain: dict[int, int] = {}  # chat -> new beginnings since a turn of it last succeeded
        self._no_use = float("-inf")  # since when no new beginning helps
        self._answers: dict[str, bool] = {}  # run -> what was said of it: asked again, it is the same

    def repairing(self, chat_id: object) -> bool:
        return chat_id in self.busy

    def worked(self, run_id: str) -> None:
        """A turn of a person's was answered: requests are taken, and what comes later is a fault of its own."""
        self._no_use = float("-inf")
        asked = self.turns.asked(run_id)
        if asked is not None:
            self._in_vain.pop(asked[0], None)

    def refused(self, run_id: str, code: str) -> bool:
        """The provider refused the request of this run. True: its message is open again, and an answer comes; False:
        the person reads the words of failure."""
        if run_id not in self._answers:
            self._answers[run_id] = self._refused(run_id, code)
            while len(self._answers) > KEEP_ANSWERS:
                del self._answers[next(iter(self._answers))]
        return self._answers[run_id]

    def _refused(self, run_id: str, code: str) -> bool:
        row = self.conn.execute(
            "SELECT m.*, r.registered_at AS ran_at FROM host_run r JOIN host_message m ON m.id = r.host_message_id "
            "WHERE r.run_id = ? AND m.kind IN ('text', 'attachment') AND m.missed_at IS NULL "
            "AND m.cancelled_at IS NULL",
            (run_id,),
        ).fetchone()
        if row is None:
            return False  # no message of a person's
        chat, now, second = int(row["chat_id"]), self.clock(), run_id.endswith(AGAIN)
        if chat not in self.busy:
            begun = self._begun.get(chat, float("-inf"))
            if float(row["ran_at"]) >= begun:  # else it ran in the conversation before
                if self._no_use > now - NO_USE_SECONDS or _NOT_THE_CONVERSATION.search(code) is not None:
                    return False
                tries = self._in_vain.get(chat, 0) if now - begun < NO_USE_SECONDS else 0
                if tries >= 2:  # a conversation without the message was refused as well
                    self._no_use = now
                    self.events.log("conversation_repair_no_use", {"code": code})
                    return False
                self._in_vain[chat] = tries + 1
                self.busy[chat] = asyncio.get_running_loop().create_task(self._repair(row, code, again=tries == 0))
                if tries > 0:  # the message is what the provider refuses: only the history is freed of it
                    return False
        if second:
            return False  # its second run already: never a third
        # its request got as far as the provider: what the model was told of the message is known (`Replay._model_saw`)
        self.conn.execute(
            "UPDATE host_run SET reached_model_at = COALESCE(reached_model_at, ?) WHERE run_id = ?", (now, run_id)
        )
        self.turns.reopen(run_id)
        if run_id.startswith(REPLAY_PREFIX):  # Core's own run of it: its second one follows (`Replay`, `FileTurns`)
            self.conn.execute("UPDATE host_message SET replayed_at = NULL WHERE id = ?", (row["id"],))
        return True

    async def _repair(self, row: sqlite3.Row, code: str, *, again: bool) -> None:
        chat, done = int(row["chat_id"]), False
        try:
            for wait in TRY_AFTER_SECONDS:
                await self.sleep(wait)
                if done := await self.begin(row):
                    break
        except Exception:
            log.exception("beginning a refused conversation anew failed")
        finally:
            now = self.clock()
            if done:
                self._begun[chat] = now
            else:  # its messages run in the old one and are refused: their people read so then
                self._no_use = now
            self.events.log("conversation_repaired", {"ok": done, "code": code, "message_again": again})
            if done and again and self.alerts is not None:  # without the message its failure is told already
                self.alerts.raise_("host_conversation_begun_anew", reason=code)
            self.busy.pop(chat, None)

    async def stop(self) -> None:
        tasks = list(self.busy.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
