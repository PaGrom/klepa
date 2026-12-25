"""Core's own outbound messages: receipts, fixed replies, and edits of its own messages (stage 2b-2).

Simplified delivery: PENDING → SENDING → CONFIRMED | RETRY_WAIT | UNKNOWN | FAILED.
UNKNOWN is never retried automatically. The fenced state machine arrives in stage 4 (docs/architecture.md: Delivery).
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import sqlite3
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from .. import blocked
from ..aio import until_stopped, wake_or_stop
from ..blocked import member_of_chat
from ..buttons import button_id
from ..db import transaction
from ..events import EventLog, utc_now_iso
from ..slowsends import SlowSends
from ..telegram.client import (
    Ambiguous,
    BadRequest,
    BotApi,
    Conflict,
    NotSent,
    TelegramError,
    TooManyRequests,
    Unauthorized,
)

MAX_ATTEMPTS = 20
STOP_SECONDS = 5.0  # a send under way at Core's stop has so long: launchd kills Core after 20, and ten are the flush's


def backoff_seconds(attempts: int) -> float:
    return float(min(300, 2 ** min(attempts, 9)))


UPLOAD_MAX_BYTES = 50 * 1024 * 1024  # what Telegram takes from a bot's upload


def tell_failed_original(outbox: Outbox, text: str, key: str, chat_id: int, payload: dict[str, Any]) -> None:
    """An original that will not go out: the person who asked for it hears so, once, in Core's words ({name}). The
    name goes in a code span, so Telegram never links a name such as evil.com/x.pdf (2a's deferred minor)."""
    named = html.escape(text, quote=False).format(name=f"<code>{html.escape(str(payload['name']), quote=False)}</code>")
    outbox.enqueue_text(f"failed:{key}", chat_id, named, parse_mode="HTML")


GONE = "gone"  # last_error of an edit whose message is no longer there, or can no longer be edited
_GONE_WORDS = ("message to edit not found", "message can't be edited", "message_id_invalid")

_RETIRED = "retired:"  # the idempotency keys of the edits that grey a message's buttons


def _sent_message(reply_to: int | None) -> int | None:
    """The Telegram message a reply names: a later file of an album is known by its message's id plus its index times
    2**32 (host.queue.PART_STRIDE), which is no message of Telegram's (#344)."""
    return None if reply_to is None else reply_to % 2**32


class Outbox:
    def __init__(
        self,
        conn: sqlite3.Connection,
        api: BotApi | None,
        events: EventLog,
        clock: Callable[[], float] = time.time,
        *,
        bot: str = "family",
        on_failed: Callable[[str, int, dict[str, Any]], object] | None = None,
        topic: str | None = None,
        mark: str | None = None,
    ) -> None:
        self.conn = conn
        self.api = api
        self.events = events
        self.clock = clock
        self.bot = bot
        self.on_failed = on_failed  # an original that will not go out: the person who asked for it hears so
        self.on_blocked: Callable[[str], object] | None = None  # a member newly blocked the family bot
        # asked before a send is tried again, with its key and since when it waits: None, it goes; a time to wait for;
        # or why it never goes any more (its last_error)
        self.before_retry: Callable[[str, float], float | str | None] = lambda key, since: None
        self.slow: SlowSends | None = None  # #999: where a slow time of Telegram's is noticed
        self._wake = asyncio.Event()
        # one-bot mode (2026-12-13): the service part's sends go into the owner's System tab, or carry `mark`
        self.topic = topic
        self.mark = mark

    def enqueue_text(
        self,
        key: str,
        chat_id: int,
        text: str,
        reply_to: int | None = None,
        reply_markup: dict[str, Any] | None = None,
        *,
        parse_mode: str | None = None,
        thread: int | None = None,
        not_before: float | None = None,
        silent: bool = False,
    ) -> bool:
        """With `not_before`, it waits in the outbox until then, or until release(). `silent`: it notifies nobody."""
        now = utc_now_iso()
        payload: dict[str, Any] = {"text": text, "reply_to": _sent_message(reply_to)}
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        if thread is not None:  # a tab Core chose; otherwise the family bot sends into the chat's own
            payload["thread"] = thread
        if parse_mode is not None:
            payload["parse_mode"] = parse_mode
        if silent:
            payload["silent"] = True
        cursor = self.conn.execute(
            """INSERT OR IGNORE INTO outbound(idempotency_key, origin, bot, method, chat_id, payload, state,
                   next_attempt_at, created_at, updated_at)
               VALUES (?, 'core', ?, 'sendMessage', ?, ?, 'PENDING', ?, ?, ?)""",
            (key, self.bot, chat_id, json.dumps(payload, ensure_ascii=False), not_before, now, now),
        )
        self._wake.set()
        return cursor.rowcount == 1

    def enqueue_document(self, key: str, chat_id: int, document: dict[str, Any], reply_to: int | None = None) -> bool:
        """A stored original to send: its path, sha256, size, MIME and the name it came with (spec 6.5)."""
        now = utc_now_iso()
        payload = document | {"reply_to": _sent_message(reply_to)}
        cursor = self.conn.execute(
            """INSERT OR IGNORE INTO outbound(idempotency_key, origin, bot, method, chat_id, payload, state,
                   created_at, updated_at)
               VALUES (?, 'core', ?, 'sendDocument', ?, ?, 'PENDING', ?, ?)""",
            (key, self.bot, chat_id, json.dumps(payload, ensure_ascii=False), now, now),
        )
        self._wake.set()
        return cursor.rowcount == 1

    def enqueue_photo(
        self,
        key: str,
        chat_id: int,
        photo: dict[str, Any],
        caption: str,
        reply_to: int | None = None,
        reply_markup: dict[str, Any] | None = None,
    ) -> bool:
        """A picture Core drew, by its path, sha256 and size: what is sent is checked to be those bytes."""
        payload = photo | {"caption": caption, "reply_to": _sent_message(reply_to), "reply_markup": reply_markup}
        return self._enqueue(key, "sendPhoto", chat_id, payload)

    def enqueue_unbutton(
        self, key: str, chat_id: int, message_id: int, reply_markup: dict[str, Any] | None = None
    ) -> bool:
        """Take the buttons off a message Core sent, by Telegram's id for it, or put `reply_markup` in their place."""
        payload: dict[str, Any] = {"message_id": message_id}
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        return self._enqueue(key, "editMessageReplyMarkup", chat_id, payload)

    def retire_buttons(
        self, key: str, chat_id: int, pressed: str | None = None, mark: str | None = None, *, anew: bool = False
    ) -> bool:
        """After a press, every kind of Core's buttons the same way (#183): the spent buttons of the message sent under
        `key` stay in sight, greyed, the pressed one ticked; Core's other buttons there stay as they were. False when
        the message is not known. `anew`: drawn from the message as it was sent, over an earlier press's ticks, when
        what they say changed (#257: marked again after an undo, for someone else)."""
        message_id = self.message_id(key)
        markup = self.retired_markup(key, pressed, mark, anew=anew)
        if message_id is None or markup is None:
            return False
        if anew:
            edits = self._edits(key)
            if edits and json.loads(edits[0]["payload"]).get("reply_markup") == markup:
                return False
            again = f":{len(edits)}" if edits else ""
            return self.enqueue_unbutton(f"{_RETIRED}{key}|{pressed}{again}", chat_id, message_id, markup)
        spent = self.conn.execute(
            "SELECT COUNT(*) FROM button_action WHERE outbound_key=? AND used_at IS NOT NULL", (key,)
        ).fetchone()[0]
        # one edit per press, and per new set of spent buttons when none is ticked (the review of #183, M1)
        return self.enqueue_unbutton(f"{_RETIRED}{key}|{pressed or f'over:{spent}'}", chat_id, message_id, markup)

    def button_of(self, key: str, action: str) -> str | None:
        """The id of the button registered under `key` whose action begins with `action`."""
        row = self.conn.execute(
            "SELECT id FROM button_action WHERE outbound_key=? AND substr(action, 1, ?)=? ORDER BY rowid LIMIT 1",
            (key, len(action), action),
        ).fetchone()
        return None if row is None else str(row[0])

    def _edits(self, key: str) -> list[sqlite3.Row]:
        """The edits that greyed the buttons of the message sent under `key`, the last first."""
        prefix = f"{_RETIRED}{key}|"  # no key has "|": one message's edits only (the review of #183, M2)
        rows: list[sqlite3.Row] = self.conn.execute(
            "SELECT payload FROM outbound WHERE substr(idempotency_key, 1, ?) = ? ORDER BY id DESC",
            (len(prefix), prefix),
        ).fetchall()
        return rows

    def retired_markup(
        self, key: str, pressed: str | None = None, mark: str | None = None, *, anew: bool = False
    ) -> dict[str, Any] | None:
        """The keyboard of the message sent under `key`, as it last stood (an earlier press's ticks stay), or with
        `anew` as it was sent, with its spent buttons (`button_action` used) greyed and `pressed` ticked: its own label
        without a leading emoji, or `mark` (who pressed it, on another person's copy)."""
        edits = [] if anew else self._edits(key)
        row = (
            edits[0]
            if edits
            else self.conn.execute("SELECT payload FROM outbound WHERE idempotency_key=?", (key,)).fetchone()
        )
        keyboard = None if row is None else (json.loads(row[0]).get("reply_markup") or {}).get("inline_keyboard")
        if not keyboard:  # sent before its keyboard was kept, or restored: left as it is rather than emptied
            return None
        spent = {
            str(each[0])
            for each in self.conn.execute(
                "SELECT id FROM button_action WHERE outbound_key=? AND used_at IS NOT NULL", (key,)
            )
        }
        return {"inline_keyboard": [[_retired(button, spent, pressed, mark) for button in line] for line in keyboard]}

    def _enqueue(self, key: str, method: str, chat_id: int, payload: dict[str, Any]) -> bool:
        now = utc_now_iso()
        cursor = self.conn.execute(
            """INSERT OR IGNORE INTO outbound(idempotency_key, origin, bot, method, chat_id, payload, state,
                   created_at, updated_at)
               VALUES (?, 'core', ?, ?, ?, ?, 'PENDING', ?, ?)""",
            (key, self.bot, method, chat_id, json.dumps(payload, ensure_ascii=False), now, now),
        )
        self._wake.set()
        return cursor.rowcount == 1

    def enqueue_edit(
        self,
        key: str,
        chat_id: int,
        message_id: int,
        text: str,
        reply_markup: dict[str, Any] | None = None,
        *,
        marked: bool = False,
    ) -> bool:
        """Rewrite a message Core sent, by Telegram's id for it; its buttons go unless `reply_markup` keeps them.
        `marked`: it was sent with this part's mark, outside its tab, and keeps it."""
        now = utc_now_iso()
        payload: dict[str, Any] = {"text": text, "message_id": message_id}
        if marked:
            payload["marked"] = True
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        cursor = self.conn.execute(
            """INSERT OR IGNORE INTO outbound(idempotency_key, origin, bot, method, chat_id, payload, state,
                   created_at, updated_at)
               VALUES (?, 'core', ?, 'editMessageText', ?, ?, 'PENDING', ?, ?)""",
            (key, self.bot, chat_id, json.dumps(payload, ensure_ascii=False), now, now),
        )
        self._wake.set()
        return cursor.rowcount == 1

    def enqueue_pin(self, key: str, chat_id: int, message_id: int, *, pinned: bool = True) -> bool:
        """Pin a message Core sent, or take its pin away."""
        method = "pinChatMessage" if pinned else "unpinChatMessage"
        return self._enqueue(key, method, chat_id, {"message_id": message_id})

    def withdraw_edits(self, chat_id: int, message_id: int, keep: str | None = None) -> None:
        """Edits of a message that have not left yet: a newer one says more, and none may land over it later."""
        self.conn.execute(
            "UPDATE outbound SET state='FAILED', last_error='withdrawn', updated_at=? WHERE bot=? AND chat_id=? "
            "AND state IN ('PENDING','RETRY_WAIT') AND method IN ('editMessageText','editMessageReplyMarkup') "
            "AND json_extract(payload, '$.message_id')=? AND idempotency_key IS NOT ?",
            (utc_now_iso(), self.bot, chat_id, message_id, keep),
        )

    def tab(self, chat_id: int) -> int | None:
        """The tab this part's sends go into, if it is made (one-bot mode) and tabs are not off."""
        topics = None if self.api is None or self.topic is None else self.api.topics
        if topics is None or self.topic is None or (topics.started and not topics.enabled):
            return None
        return topics.stored(chat_id, self.topic)

    def tabs_known(self) -> bool:
        """False until Telegram has said in this run whether there are tabs."""
        topics = None if self.api is None or self.topic is None else self.api.topics
        return topics is None or topics.started

    def _outdated(self, row: sqlite3.Row, payload: dict[str, Any]) -> bool:
        """A newer text of the same message is queued, sent or perhaps sent: this one would cover it."""
        return (
            row["method"] == "editMessageText"
            and self.conn.execute(
                "SELECT 1 FROM outbound WHERE id > ? AND bot = ? AND chat_id = ? AND method = 'editMessageText' "
                "AND state != 'FAILED' AND json_extract(payload, '$.message_id') = ?",
                (row["id"], self.bot, row["chat_id"], payload["message_id"]),
            ).fetchone()
            is not None
        )

    def _goes_again(self, row: sqlite3.Row) -> bool:
        answer = self.before_retry(row["idempotency_key"], datetime.fromisoformat(row["created_at"]).timestamp())
        if isinstance(answer, str):
            self._set(row["id"], "FAILED", last_error=answer)
        elif answer is not None:
            self._set(row["id"], "RETRY_WAIT", next_attempt_at=answer)
        return answer is None

    def error(self, key: str) -> str | None:
        """Why the send or edit of this key failed, once it did."""
        row = self.conn.execute(
            "SELECT last_error FROM outbound WHERE idempotency_key=? AND state='FAILED'", (key,)
        ).fetchone()
        return None if row is None else str(row[0])

    def state(self, key: str) -> str | None:
        row = self.conn.execute("SELECT state FROM outbound WHERE idempotency_key=?", (key,)).fetchone()
        return None if row is None else str(row[0])

    def release(self, key: str) -> None:
        """A send held with `not_before` may leave now."""
        self.conn.execute(
            "UPDATE outbound SET next_attempt_at=NULL, updated_at=? WHERE idempotency_key=? AND state='PENDING'",
            (utc_now_iso(), key),
        )
        self._wake.set()

    def withdraw(self, key: str) -> bool:
        """A send that has not left yet and is no longer wanted never leaves."""
        return (
            self.conn.execute(
                "UPDATE outbound SET state='FAILED', last_error='withdrawn', updated_at=? "
                "WHERE idempotency_key=? AND state IN ('PENDING','RETRY_WAIT')",
                (utc_now_iso(), key),
            ).rowcount
            == 1
        )

    async def _send_in_tab(self, chat_id: int, payload: dict[str, Any], purpose: str) -> dict[str, Any]:
        """The service part's send (one-bot mode): into its tab, made again once when Telegram says it is gone (the
        final review's C1); with no tab, without one and with the mark."""
        api = self.api
        assert api is not None
        topics = api.topics

        async def send() -> tuple[int | None, dict[str, Any]]:
            thread = None if topics is None else await topics.thread(chat_id, purpose)
            text = payload["text"] if thread is not None or not self.mark else self.mark + payload["text"]
            result = await api.send_message(
                chat_id,
                text,
                payload.get("reply_to"),
                payload.get("reply_markup"),
                parse_mode=payload.get("parse_mode"),
                thread=thread,
                auto_topic=False,
                silent=payload.get("silent") is True,
            )
            return thread, result

        try:
            return (await send())[1]
        except BadRequest as exc:
            if topics is None or "thread not found" not in exc.description.lower():
                raise
            gone = topics.stored(chat_id, purpose)
            if gone is None:
                raise
            topics.forget(chat_id, gone)
            return (await send())[1]

    def message_id(self, key: str) -> int | None:
        """Telegram's message id of a confirmed send, by idempotency key (a confirmed edit's: the message it edited)."""
        row = self.conn.execute("SELECT telegram_message_id FROM outbound WHERE idempotency_key=?", (key,)).fetchone()
        return None if row is None or row[0] is None else int(row[0])

    def recover(self) -> int:
        """After a crash, a send that may have left becomes UNKNOWN (never resent automatically)."""
        return self.conn.execute(
            "UPDATE outbound SET state='UNKNOWN', updated_at=? WHERE state='SENDING' AND bot=?",
            (utc_now_iso(), self.bot),
        ).rowcount

    def _set(self, row_id: int, state: str, **fields: Any) -> None:
        columns = "".join(f", {name}=?" for name in fields)
        self.conn.execute(
            f"UPDATE outbound SET state=?, updated_at=?{columns} WHERE id=?",
            (state, utc_now_iso(), *fields.values(), row_id),
        )

    async def send_due(self, stop: asyncio.Event | None = None) -> int:
        assert self.api is not None
        if self.slow is not None:
            waiting = self.conn.execute("SELECT id FROM outbound WHERE bot=? AND state='RETRY_WAIT'", (self.bot,))
            self.slow.only(f"{self.bot}:", {f"{self.bot}:{row['id']}" for row in waiting})
        rows = self.conn.execute(
            """SELECT * FROM outbound WHERE origin='core' AND bot=? AND state IN ('PENDING','RETRY_WAIT')
               AND (next_attempt_at IS NULL OR next_attempt_at <= ?) ORDER BY id LIMIT 20""",
            (self.bot, self.clock()),
        ).fetchall()
        confirmed = 0
        for row in rows:
            if stop is not None and stop.is_set():
                break
            if row["state"] == "RETRY_WAIT" and not self._goes_again(row):
                if self.slow is not None:
                    self.slow.ended(f"{self.bot}:{row['id']}", through=False)
                continue
            with transaction(self.conn):
                claimed = self.conn.execute(
                    "UPDATE outbound SET state='SENDING', attempts=attempts+1, updated_at=? "
                    "WHERE id=? AND state IN ('PENDING','RETRY_WAIT')",
                    (utc_now_iso(), row["id"]),
                ).rowcount
            if not claimed:
                continue
            payload = json.loads(row["payload"])
            attempts = row["attempts"] + 1
            if self._outdated(row, payload):
                self._set(row["id"], "FAILED", last_error="withdrawn")
                continue
            key, through = f"{self.bot}:{row['id']}", False
            if self.slow is not None:
                self.slow.began(key, late=row["method"] not in ("sendDocument", "sendPhoto"))
            try:
                if row["method"] == "sendDocument":
                    result = await self._send_document(row["chat_id"], payload)
                elif row["method"] == "sendPhoto":
                    result = await self._send_photo(row["chat_id"], payload)
                elif row["method"] == "editMessageText":
                    result = await self._edit(row["chat_id"], payload)
                elif row["method"] == "editMessageReplyMarkup":
                    result = await self._unbutton(row["chat_id"], payload)
                elif row["method"] == "pinChatMessage":
                    await self.api.pin_message(row["chat_id"], payload["message_id"])
                    result = {"message_id": payload["message_id"]}
                elif row["method"] == "unpinChatMessage":
                    await self.api.unpin_message(row["chat_id"], payload["message_id"])
                    result = {"message_id": payload["message_id"]}
                elif self.topic is not None and payload.get("thread") is None:
                    result = await self._send_in_tab(int(row["chat_id"]), payload, self.topic)
                else:
                    result = await self.api.send_message(
                        row["chat_id"],
                        payload["text"],
                        payload.get("reply_to"),
                        payload.get("reply_markup"),
                        parse_mode=payload.get("parse_mode"),
                        thread=payload.get("thread"),
                        silent=payload.get("silent") is True,
                    )
            except (NotSent, Unauthorized) as exc:
                state = "FAILED" if attempts >= MAX_ATTEMPTS else "RETRY_WAIT"
                self._set(
                    row["id"],
                    state,
                    next_attempt_at=self.clock() + backoff_seconds(attempts),
                    last_error=type(exc).__name__,
                )
                if state == "FAILED":
                    self._told(row, payload)
            except TooManyRequests as exc:
                self._set(
                    row["id"],
                    "RETRY_WAIT",
                    attempts=row["attempts"],  # Telegram's "not now" is none of the tries of a send that cannot leave
                    next_attempt_at=self.clock() + (exc.retry_after or 1.0),
                    last_error="TooManyRequests",
                )
                if self.slow is not None:
                    self.slow.refused(key)
                continue
            except (BadRequest, Conflict) as exc:
                if exc.code == 403 and self._blocked(int(row["chat_id"])):
                    self._set(row["id"], "FAILED", last_error="blocked")
                    self._told(row, payload)
                    continue
                self._set(row["id"], "FAILED", last_error=GONE if _is_gone(row["method"], exc) else str(exc.code))
                self.events.log("outbound_failed", {"outbound_id": row["id"], "code": exc.code})
                self._told(row, payload)
            except Ambiguous as exc:
                self._set(row["id"], "UNKNOWN", last_error=type(exc).__name__)
                self.events.log("outbound_unknown", {"outbound_id": row["id"]})
            except asyncio.CancelledError:  # Core stops in good order: nobody waits for the answer, which is no crash
                self._set(row["id"], "UNKNOWN", last_error="Ambiguous")
                self.events.log("outbound_unknown", {"outbound_id": row["id"]})
                raise
            except Exception as exc:  # a request that could not even be built: this send fails, Core goes on
                self._set(row["id"], "FAILED", last_error=type(exc).__name__)
                self.events.log("outbound_failed", {"outbound_id": row["id"], "error": type(exc).__name__})
                self._told(row, payload)
            else:
                self._set(row["id"], "CONFIRMED", telegram_message_id=int(result["message_id"]))
                if self.bot == "family":
                    self._unblocked(int(row["chat_id"]))
                if self.bot == "service":  # every send of the service bot is an event of its own (spec §8)
                    self.events.log("service_sent", {"outbound_id": row["id"], "key": row["idempotency_key"]})
                confirmed += 1
                through = True
            if self.slow is not None:
                self.slow.ended(key, through=through)
        return confirmed

    async def _edit(self, chat_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        assert self.api is not None
        text = f"{self.mark}{payload['text']}" if self.mark and payload.get("marked") else payload["text"]
        try:
            await self.api.edit_message_text(
                chat_id, payload["message_id"], text, reply_markup=payload.get("reply_markup")
            )
        except BadRequest as exc:
            if "not modified" not in exc.description.lower():  # already says so: the edit is done
                raise
        return {"message_id": payload["message_id"]}

    async def _unbutton(self, chat_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        assert self.api is not None
        try:
            await self.api.edit_message_reply_markup(chat_id, payload["message_id"], payload.get("reply_markup"))
        except BadRequest as exc:
            if "not modified" not in exc.description.lower():  # it has no buttons any more: done
                raise
        return {"message_id": payload["message_id"]}

    async def _send_photo(self, chat_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        """Read the picture once, check it is the one Core drew, and send exactly those bytes."""
        assert self.api is not None
        data = _checked(payload, "sendPhoto")
        return await self.api.send_photo(
            chat_id, data, payload["caption"], payload.get("reply_to"), payload.get("reply_markup")
        )

    def _blocked(self, chat_id: int) -> bool:
        """A 403 in a member's own chat: she blocked the family bot. False for any other chat or bot."""
        person = member_of_chat(self.conn, chat_id) if self.bot == "family" else None
        if person is None:
            return False
        if blocked.mark(self.conn, chat_id, person):
            self.events.log("member_blocked_bot", {"person": person})
            if self.on_blocked is not None:
                self.on_blocked(person)
        return True

    def _unblocked(self, chat_id: int) -> None:
        if blocked.clear(self.conn, chat_id):
            self.events.log("member_unblocked_bot", {"person": member_of_chat(self.conn, chat_id), "by": "send"})

    def _told(self, row: sqlite3.Row, payload: dict[str, Any]) -> None:
        if row["method"] == "sendDocument" and self.on_failed is not None:
            self.on_failed(row["idempotency_key"], int(row["chat_id"]), payload)

    async def _send_document(self, chat_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        """By Telegram's id for the file when it has one: no upload, at any size (the owner, 2026-12-05). Otherwise, or
        when Telegram refuses the id, read the file once, check it is the stored original, and send exactly those bytes
        (spec 6.5); the id Telegram gives the upload is kept for the next time."""
        assert self.api is not None
        by_id = payload.get("by_id")
        if isinstance(by_id, dict):
            try:
                return await self.api.send_by_id(
                    str(by_id["method"]), str(by_id["field"]), chat_id, str(by_id["file_id"]), payload.get("reply_to")
                )
            except BadRequest as exc:
                # a blocked bot, a gone chat, or a tab gone twice (#229): the upload would fail the same way
                if exc.code != 400 or "thread not found" in exc.description.lower():
                    raise
                # an id Telegram no longer holds, or one this method does not take: the stored bytes go instead
                self.events.log(
                    "sent_by_id_refused", {"method": str(by_id["method"]), "description": exc.description[:200]}
                )
        if int(payload.get("size") or 0) > UPLOAD_MAX_BYTES:  # read whole, and refused by Telegram all the same
            raise BadRequest("sendDocument", 400, "larger than the upload limit: it goes by Telegram's id only")
        data = _checked(payload, "sendDocument")
        result = await self.api.send_document(
            chat_id, data, payload["name"], payload["mime"], payload.get("reply_to"), caption=payload.get("caption")
        )
        file_id = (result.get("document") or {}).get("file_id")
        if isinstance(file_id, str) and payload.get("evidence_id"):
            self.conn.execute(
                "UPDATE evidence SET sent_file_id = ? WHERE id = ? AND sent_file_id IS NULL",
                (file_id, payload["evidence_id"]),
            )
        return result

    async def run(self, stop: asyncio.Event) -> None:
        # this loop is the only sender while it runs: what an earlier run left SENDING (keep_running restarts the
        # service outbox after an error) is resolved as after a crash (stage 1b's deferred minor)
        self.recover()
        while not stop.is_set():
            await until_stopped(stop, self.send_due(stop), grace=STOP_SECONDS)
            self._wake.clear()
            await wake_or_stop(self._wake, stop, 1.0)


def _is_gone(method: str, exc: TelegramError) -> bool:
    return method == "editMessageText" and any(words in exc.description.lower() for words in _GONE_WORDS)


def _checked(payload: dict[str, Any], method: str) -> bytes:
    """The file's bytes, read once, if they are the ones recorded: a file put in its place is never sent."""
    try:
        data = Path(payload["path"]).read_bytes()
    except OSError as exc:
        raise BadRequest(method, 400, f"the file is unreadable: {type(exc).__name__}") from None
    if len(data) != payload["size"] or hashlib.sha256(data).hexdigest() != payload["sha256"]:
        raise BadRequest(method, 400, "the file is not the stored one")
    return data


def _retired(button: dict[str, Any], spent: set[str], pressed: str | None, mark: str | None) -> dict[str, Any]:
    data = None if button.get("callback_data") is None else button_id(button["callback_data"])
    if data is None or data not in spent:
        return button  # greyed already, or not spent: as it stands
    if data == pressed:
        first, _, rest = str(button["text"]).partition(" ")  # its own emoji gives way to the tick
        label = mark or (rest if rest and not any(char.isalnum() for char in first) else str(button["text"]))
        return {"text": f"✓ {label}", "disabled": {}, "style": "success"}
    return {"text": button["text"], "disabled": {}}
