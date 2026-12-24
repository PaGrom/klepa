"""#815: a conversation the model's provider refuses is begun anew, and the message that failed gets its answer.

The provider reads the whole conversation with each request. When it refuses the request itself (an id of a tool call it
does not take, a part it cannot read), what it dislikes stands in the history, so every later message of the
conversation is refused too, and nothing in it mends that: only a new beginning does (sessions.begin_anew, the reset of
#766: the text stays in the gateway's store, and what Klepa noted stays findable).

The plugin asks before OpenClaw sends the words of failure (`turn_refused`). Core opens the message again, and while the
conversation begins anew nothing of that chat is started; then the replay, or the file loop, answers the message. So
nobody reads "I could not answer" for it, and does not have to ask again. The reset also ends a turn that runs in the
session by then, and drops what waits behind it: those messages are answered the same way.

When the message is refused by the new conversation too, the fault is in the message itself, which now stands in the
history again: its person reads the words of failure, and the conversation is begun anew once more, without it. So it
goes with every refusal until an answer succeeds: the history holds nothing but refused messages then, and freeing it of
them costs nothing. But three in a row may mean that the fault is in what every request carries (the instruction, the
tools): then no other conversation is begun anew until somebody's answer succeeds, or for an hour.
"""

from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
import time
from collections.abc import Awaitable, Callable, Collection

from ..alerts import Alerts
from ..events import EventLog
from .turns import AGAIN, REPLAY_PREFIX, TurnRegistry

log = logging.getLogger(__name__)

NO_USE_SECONDS = 3600.0  # after new beginnings that did not help, or one that failed
KEEP_ANSWERS = 50
QUEUED_SECONDS = 3600.0  # nothing waits in the gateway for longer behind a turn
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
        session: Callable[[sqlite3.Row], str],
        events: EventLog,
        *,
        alerts: Alerts | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
    ) -> None:
        self.conn = conn
        self.turns = turns
        self.begin = begin  # a session begins anew: True once done
        self.session = session  # the one a message's runs are on: its chat's own, or its topic's
        self.events = events
        self.alerts = alerts
        self.clock = clock
        self.sleep = sleep
        self.busy: dict[str, tuple[int, asyncio.Task[None]]] = {}  # the sessions begun anew now, and whose chat it is
        self._begun: dict[str, float] = {}  # session -> when it was last begun anew
        self._in_vain: dict[str, int] = {}  # session -> refusals since a turn of it last succeeded
        self._no_use = float("-inf")  # since when a first new beginning is not worth it
        self._answers: dict[str, bool] = {}  # run -> what was said of it: asked again, it is the same

    def repairing(self, chat_id: object) -> bool:
        return any(chat == chat_id for chat, _ in self.busy.values())

    def begun_anew(self, keys: Collection[str]) -> None:
        """Somebody else began these sessions anew, a forget say (host/forgetreset.py): a refusal told late, of a run
        from before, is no fault of what is there now, and its reset would end the turns just started in it."""
        for key in keys:
            self._begun[key] = self.clock()
            self._in_vain.pop(key, None)

    def worked(self, run_id: str) -> None:
        """A turn of a person's was answered: requests are taken, and what comes later is a fault of its own."""
        self._no_use = float("-inf")
        row = self._message(run_id)
        if row is not None:
            self._in_vain.pop(self.session(row), None)

    def _message(self, run_id: str) -> sqlite3.Row | None:
        """The person's message a run answers, with the time it ran at (`ran_at`)."""
        row: sqlite3.Row | None = self.conn.execute(
            "SELECT m.*, r.registered_at AS ran_at FROM host_run r JOIN host_message m ON m.id = r.host_message_id "
            "WHERE r.run_id = ? AND m.kind IN ('text', 'attachment')",
            (run_id,),
        ).fetchone()
        return row

    def refused(self, run_id: str, code: str) -> bool:
        """The provider refused the request of this run. True: its message is open again, and an answer comes; False:
        the person reads the words of failure."""
        if run_id not in self._answers:
            self._answers[run_id] = self._refused(run_id, code)
            while len(self._answers) > KEEP_ANSWERS:
                del self._answers[next(iter(self._answers))]
        return self._answers[run_id]

    def _refused(self, run_id: str, code: str) -> bool:
        row = self._message(run_id)
        if row is None or row["missed_at"] is not None or row["cancelled_at"] is not None:
            return False  # no message of a person's that still wants an answer
        key, now, second = self.session(row), self.clock(), run_id.endswith(AGAIN)
        begun = self._begun.get(key, float("-inf"))
        if key not in self.busy and float(row["ran_at"]) >= begun:  # else it ran in the conversation before
            if _NOT_THE_CONVERSATION.search(code) is not None:
                return False
            tries = self._in_vain.get(key, 0)
            waits = now - self._no_use < NO_USE_SECONDS
            if tries == 0 and waits:
                return False
            self._in_vain[key] = tries + 1
            if tries >= 2 and not waits:  # a conversation without the message was refused as well
                self._no_use = now
                self.events.log("conversation_repair_no_use", {"code": code})
            # its message gets a second try after an hour too: what was refused then may be long over
            again = not second and (tries == 0 or (now - begun >= NO_USE_SECONDS and not waits))
            task = asyncio.get_running_loop().create_task(self._repair(key, code, run_id, again=again))
            self.busy[key] = (int(row["chat_id"]), task)
            if not again:  # the message is what the provider refuses: only the history is freed of it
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

    async def _repair(self, key: str, code: str, refused: str, *, again: bool) -> None:
        chat, done = self.busy[key][0], False
        began = asked = self.clock()
        try:
            for wait in TRY_AFTER_SECONDS:
                await self.sleep(wait)
                asked = self.clock()
                if done := await self.begin(key):
                    break
        except Exception:
            log.exception("beginning a refused conversation anew failed")
        finally:
            now = self.clock()
            if done:
                self._begun[key] = now
            else:  # its messages run in the old one and are refused: their people read so then
                self._no_use = now
            self.busy.pop(key, None)  # before anything that may fail: the chat must not wait for ever
        try:
            if done:
                self._take_back(chat, key, refused, began, asked)
            self.events.log("conversation_repaired", {"ok": done, "code": code, "message_again": again})
            if done and again and self.alerts is not None:  # without the message its failure is told already
                self.alerts.raise_("host_conversation_begun_anew", reason=code)
        except Exception:
            log.exception("what follows a new beginning failed")

    def _take_back(self, chat: int, key: str, refused: str, began: float, asked: float) -> None:
        """The reset ended the session's running turn and dropped what waited in the gateway behind it. Their messages
        are open for the replay, or the file loop, but the refused one's (`_refused` decided on it). The runs are ended
        and not reopened: a success heard of late still closes its message, and nobody is answered twice. One that began
        since the reset was `asked` for may be of the new conversation, and tells its own end. A message whose second
        run was cut is told lost, as ever."""
        cut = self.conn.execute(
            "SELECT m.*, r.run_id FROM host_run r JOIN host_message m ON m.id = r.host_message_id "
            "WHERE m.chat_id = ? AND m.kind IN ('text', 'attachment') AND r.run_id != ? AND m.answered_at IS NULL "
            "AND m.missed_at IS NULL AND m.cancelled_at IS NULL "
            "AND (r.ended_at IS NULL OR (r.succeeded = 0 AND r.ended_at >= ?)) AND r.registered_at <= ?",
            (chat, refused, began, asked),
        ).fetchall()
        for row in cut:
            if self.session(row) != key:
                continue
            self.turns.ended(row["run_id"])
            first = f"{REPLAY_PREFIX}{int(row['id'])}"
            if row["run_id"] == first:
                self.conn.execute(
                    "UPDATE host_message SET replayed_at = NULL WHERE id = ? "
                    "AND NOT EXISTS (SELECT 1 FROM host_run WHERE run_id = ?)",
                    (row["id"], first + AGAIN),
                )
        waited = self.conn.execute(  # OpenClaw had them, and began no turn yet
            "SELECT * FROM host_message m WHERE chat_id = ? AND kind = 'text' AND created_at >= ? "
            "AND spooled_at IS NULL AND replayed_at IS NULL AND answered_at IS NULL AND missed_at IS NULL "
            "AND cancelled_at IS NULL AND joined_to IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM host_run r WHERE r.host_message_id = m.id)",
            (chat, began - QUEUED_SECONDS),
        ).fetchall()
        for row in waited:
            if self.session(row) == key:
                self.conn.execute("UPDATE host_message SET spooled_at = ? WHERE id = ?", (self.clock(), row["id"]))

    async def stop(self) -> None:
        tasks = [task for _, task in self.busy.values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
