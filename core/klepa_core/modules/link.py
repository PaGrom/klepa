"""A person links an account to a module (#635). The model asks for the secret in its own words, and the person's next
message is Core's alone: it is taken at the dispatch, before anything of it is written, stored in a file of its own,
deleted from the chat and tried. What Core says of it is fixed text, as no model sees that message.

A secret that comes late is caught too, for a day after any wait. A message counts by when it was sent.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import sqlite3
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict
from typing import Any

from ..db import transaction
from ..events import EventLog
from ..host.adapter import as_id
from ..locale import Locale, available_locales, load_locale
from ..telegram.client import BadRequest
from .bundle import Field, spaced
from .store import ModuleStore

WAIT_SECONDS = 1800.0
LATE_SECONDS = 86_400.0
MISTYPED_CHARS = 100

log = logging.getLogger(__name__)


def looks_mistyped(text: str) -> bool:
    """It is not what was asked for, but could be it with a slip: one short line of ASCII, no question, no command."""
    line = spaced(text).strip()
    return (
        0 < len(line) <= MISTYPED_CHARS and line.isascii() and line.isprintable() and "?" not in line and line[0] != "/"
    )


class Linking:
    def __init__(
        self,
        store: ModuleStore,
        attempt: Callable[[str, str], Awaitable[str]],
        say: Callable[[str, int, str], object],
        delete: Callable[[int, int], Awaitable[None]],
        events: EventLog,
        locale: Locale,
        people: Mapping[int, str],
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.store, self.conn = store, store.conn
        self.attempt = attempt  # does what was given work? "ok", "refused" or "failed" (ModuleHub.try_link)
        self.say = say  # a key, a chat and Core's own text
        self.delete = delete
        self.events = events
        self.locale = locale
        self.people = people  # a member's Telegram id, which is their chat's too -> who they are
        self.clock = clock
        self.words = frozenset().union(*(load_locale(code).cancel_words for code in available_locales()))
        self._trying: set[str] = set()
        self._tasks: set[asyncio.Task[None]] = set()  # kept till they end: the loop holds tasks only weakly

    # --- the wait ---

    def ask(self, person_id: str, chat_id: int, module_id: str, plain: Mapping[str, str]) -> str:
        """From now on this person's next message is the secret. What the model is told."""
        module = self.store.get(module_id)
        if module is None or module.connect is None:
            raise ValueError("no module that links")
        secret, now = module.connect.secret, self.clock()
        asked = since = now
        before = self._wait(person_id)
        if before is not None and now <= _end(before) + LATE_SECONDS:
            since = before["since"]  # what they sent for the earlier ask may still be on its way
            if before["ended_at"] is None and before["module_id"] == module_id:
                asked = before["asked_at"]
        self.conn.execute(
            "INSERT OR REPLACE INTO module_link_wait(person_id, chat_id, module_id, plain, asks_for, since, asked_at, "
            "until, ended_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL)",
            (
                person_id,
                chat_id,
                module_id,
                json.dumps(dict(plain)),
                json.dumps(asdict(secret)),
                since,
                asked,
                now + WAIT_SECONDS,
            ),
        )
        self.events.log("module_link_asked", {"module": module_id, "person": person_id})
        return (
            f"What to ask for: {secret.help}. Ask the person to send it here as their next message, alone. "
            "You will not see it. Klepa's own message then says whether it worked. They have "
            f"{WAIT_SECONDS / 60:.0f} minutes; to leave it they write: {self.locale.cancel_words[0]}."
        )

    def waiting(self) -> list[dict[str, Any]]:
        """For the plugin, which holds back the same messages while Core is down. Times in whole seconds."""
        found = []
        for wait in self.conn.execute("SELECT * FROM module_link_wait ORDER BY person_id"):
            late = _end(wait) + LATE_SECONDS
            if late >= self.clock():
                found.append(
                    {
                        "chat": int(wait["chat_id"]),
                        "since": math.floor(wait["since"]),
                        "asked": math.floor(wait["asked_at"]),
                        "until": math.floor(_end(wait)),
                        "late": math.floor(late),
                        "pattern": _secret(wait).pattern,
                    }
                )
        return found

    def _wait(self, person_id: str) -> sqlite3.Row | None:
        row: sqlite3.Row | None = self.conn.execute(
            "SELECT * FROM module_link_wait WHERE person_id = ?", (person_id,)
        ).fetchone()
        return row

    # --- the message ---

    def took(self, facts: Mapping[str, Any]) -> bool:
        """The message was claimed already."""
        row = self.conn.execute(
            "SELECT 1 FROM module_secret_message WHERE chat_id = ? AND message_id = ?",
            (as_id(facts.get("chat_id")), as_id(facts.get("message_id"))),
        ).fetchone()
        return row is not None

    async def claim(self, facts: Mapping[str, Any]) -> bool:
        """True: this message was the secret's, and nothing else may see it. An error before that is known is the
        caller's: Core then has not taken the message at all."""
        chat, message_id, text = as_id(facts.get("chat_id")), as_id(facts.get("message_id")), facts.get("text")
        person_id = self.people.get(as_id(facts.get("sender_id")) or 0)
        if chat is None or message_id is None or person_id is None or not isinstance(text, str):
            return False
        if self.took(facts):
            return True  # OpenClaw brings it again
        wait = self._wait(person_id)
        if wait is None or wait["chat_id"] != chat or facts.get("media") is True or facts.get("files"):
            return False
        date = facts.get("date")
        sent = date // 1000 if isinstance(date, int) and not isinstance(date, bool) else self.clock()
        kind = self._kind(wait, text, sent)
        if kind is None:
            return False
        try:
            self._take(wait, kind, text, chat, message_id)
        except Exception as exc:  # it may hold the secret, and so may the error's text
            log.warning("taking what a person linked failed: %s", type(exc).__name__)
            with contextlib.suppress(sqlite3.Error):
                self.conn.execute(
                    "INSERT OR IGNORE INTO module_secret_message(chat_id, message_id, at) VALUES (?, ?, ?)",
                    (chat, message_id, self.clock()),
                )
            self._later(self._answer(chat, message_id, self.locale.text("link_not_taken")))
        return True

    def _kind(self, wait: sqlite3.Row, text: str, sent: float) -> str | None:
        """What a message is to this wait: secret, mistyped, stop, late, or None, an ordinary one."""
        secret = _secret(wait)
        matches = secret.taken(text) is not None
        if wait["ended_at"] is None and int(wait["asked_at"]) <= sent <= wait["until"]:
            if text.strip().strip(".!?\u2026").strip().casefold() in self.words:
                return "stop"
            if matches:
                return "secret"
            return "mistyped" if looks_mistyped(text) or secret.among(text, anywhere=True) else None
        matches = matches or secret.among(text, anywhere=False)
        return "late" if matches and int(wait["since"]) <= sent <= _end(wait) + LATE_SECONDS else None

    def _take(self, wait: sqlite3.Row, kind: str, text: str, chat: int, message_id: int) -> None:
        person_id, module_id = str(wait["person_id"]), str(wait["module_id"])
        if kind == "secret" and not self._is_on(wait):
            kind = "gone"
        if kind == "secret":
            secret = _secret(wait)
            values = {**json.loads(wait["plain"]), secret.name: secret.taken(text) or ""}
            self.store.link(module_id, person_id, values)
        with transaction(self.conn):
            self.conn.execute(
                "INSERT INTO module_secret_message(chat_id, message_id, at) VALUES (?, ?, ?)",
                (chat, message_id, self.clock()),
            )
            if kind in ("secret", "stop", "gone"):
                self.conn.execute(
                    "UPDATE module_link_wait SET ended_at = ? WHERE person_id = ?", (self.clock(), person_id)
                )
        self.events.log("module_link_message", {"module": module_id, "person": person_id, "kind": kind})
        if kind == "secret":
            self._trying.add(person_id)
            self._later(self._try(wait, chat, message_id))
        elif kind == "stop":
            self.say(f"link:{chat}:{message_id}", chat, self.locale.text("link_stopped"))
        elif kind == "late" and person_id in self._trying:  # sent twice: the first is being tried
            self._later(self._answer(chat, message_id, None))
        else:
            self._later(self._answer(chat, message_id, self._said(wait, f"link_{kind}")))

    def _is_on(self, wait: sqlite3.Row) -> bool:
        """The person still has the module, and it still asks for the same."""
        module = next((one for one in self.store.of(wait["person_id"]) if one.id == wait["module_id"]), None)
        if module is None or module.connect is None:
            return False
        return {*json.loads(wait["plain"]), _secret(wait).name} == set(module.connect.names)

    # --- after it, in the background: a dispatch has five seconds ---

    async def _answer(self, chat: int, message_id: int, text: str | None) -> None:
        deleted = await self._delete(chat, message_id)
        parts = [text, None if deleted else self.locale.text("link_delete_it")]
        if said := "\n\n".join(part for part in parts if part is not None):
            self.say(f"link:{chat}:{message_id}", chat, said)

    async def _try(self, wait: sqlite3.Row, chat: int, message_id: int) -> None:
        person_id, module_id = str(wait["person_id"]), str(wait["module_id"])
        try:
            await self._answer(chat, message_id, self.locale.text("link_secret"))
            outcome = await self.attempt(module_id, person_id)
            if outcome != "ok":
                self.store.unlink(module_id, person_id)
                now = self.clock()
                self.conn.execute(  # it waits again, unless they were asked for something else meanwhile
                    "UPDATE module_link_wait SET ended_at = NULL, until = ? "
                    "WHERE person_id = ? AND module_id = ? AND asked_at = ? AND ended_at IS NOT NULL",
                    (now + WAIT_SECONDS, person_id, module_id, wait["asked_at"]),
                )
            self.events.log("module_link_tried", {"module": module_id, "person": person_id, "outcome": outcome})
            self.say(f"link:{chat}:{message_id}:tried", chat, self._said(wait, f"link_{outcome}"))
        finally:
            self._trying.discard(person_id)

    async def _delete(self, chat: int, message_id: int) -> bool:
        try:
            await self.delete(chat, message_id)
        except BadRequest as exc:
            return "not found" in exc.description.lower()  # the person deleted it themselves
        except Exception as exc:
            log.warning("a linked secret's message could not be deleted: %s", type(exc).__name__)
            return False
        return True

    def _said(self, wait: sqlite3.Row, key: str) -> str:
        module = self.store.get(str(wait["module_id"]))
        return self.locale.text(key).format(
            title=wait["module_id"] if module is None else module.title,
            help=_secret(wait).said(self.locale.code),
            word=self.locale.cancel_words[0],
        )

    def _later(self, work: Any) -> None:
        task = asyncio.create_task(self._guarded(work))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    @staticmethod
    async def _guarded(work: Awaitable[None]) -> None:
        try:
            await work
        except Exception as exc:  # never its text
            log.warning("answering what a person linked failed: %s", type(exc).__name__)

    async def settle(self) -> None:
        """Until all that goes on in the background is done."""
        while self._tasks:
            await asyncio.wait(set(self._tasks))


def forget_old(conn: sqlite3.Connection, *, now: float) -> None:
    """Waits and taken messages of more than a day ago, which nothing asks about any more."""
    old = now - LATE_SECONDS
    conn.execute("DELETE FROM module_link_wait WHERE MIN(until, COALESCE(ended_at, until)) < ?", (old,))
    conn.execute("DELETE FROM module_secret_message WHERE at < ?", (old,))


def _end(wait: sqlite3.Row) -> float:
    return float(wait["until"] if wait["ended_at"] is None else min(wait["until"], wait["ended_at"]))


def _secret(wait: sqlite3.Row) -> Field:
    return Field(**json.loads(wait["asks_for"]))
