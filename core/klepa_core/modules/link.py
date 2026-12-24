"""A person links an account to a module (#635). They are asked for the secret, and their next message is Core's
alone: it is taken at the dispatch, before anything of it is written, stored in a file of its own, deleted from the chat
and tried. What Core says of it is fixed text, as no model sees that message.

A secret that comes late is caught too, for a day after any wait. A message counts by when it was sent.

For a mailbox (#880) Core first finds the server of the address and asks the person about it. Their press on Yes is the
permission, for that address and that server alone; before it no password is taken, and Core itself says how to get one.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import re
import secrets
import sqlite3
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, replace
from typing import Any

from ..buttons import SERVER_ACTION, callback_data
from ..db import transaction
from ..events import EventLog
from ..gatekeeper.outbox import Outbox
from ..host.adapter import as_id
from ..host.tools import ToolRefused
from ..locale import Locale, available_locales, load_locale
from ..telegram.client import BadRequest
from .bundle import ANY_WORD, Field, spaced
from .mailserver import PORT, Ending, Finder, Found, service_named
from .store import ModuleStore

WAIT_SECONDS = 1800.0
LATE_SECONDS = 86_400.0
MISTYPED_CHARS = 100
STATE = "_ask"  # how far it is, kept beside what the person gave: no field may be called so
# before the server is known: 16 letters, as the app passwords of most services
ANY_LETTERS = "[a-z]{4}[ -]?[a-z]{4}[ -]?[a-z]{4}[ -]?[a-z]{4}"
_WORD = re.compile(r"(?!/)(?!.*(?:://|[wW]{3}\.|\S@\S+\.[A-Za-z]{2}))[!-~]{6,64}")

log = logging.getLogger(__name__)


def looks_mistyped(text: str) -> bool:
    """It is not what was asked for, but could be it with a slip: one short line of ASCII, no question, no command."""
    line = spaced(text).strip()
    return (
        0 < len(line) <= MISTYPED_CHARS and line.isascii() and line.isprintable() and "?" not in line and line[0] != "/"
    )


def is_word(text: str) -> bool:
    """The whole message could be a password of a service that does not say what its passwords look like. The plugin
    has the same rule (tests/adapter/word_cases.json)."""
    word = spaced(text).strip()
    return _WORD.fullmatch(word) is not None and (len(word) >= 8 or _both(word))


def is_mixed(text: str) -> bool:
    """And it has a letter and a digit, as few plain words do."""
    return is_word(text) and _both(text)


def holds_mixed(text: str) -> bool:
    """A line of it is such a word, or what follows a colon or an equals sign."""
    lines = [line for line in spaced(text).splitlines() if "://" not in line]
    return any(is_mixed(part) for line in lines for part in (line, line.partition(":")[2], line.partition("=")[2]))


def _both(word: str) -> bool:
    return re.search("[A-Za-z]", word) is not None and re.search("[0-9]", word) is not None


class Linking:
    def __init__(
        self,
        store: ModuleStore,
        attempt: Callable[[str, str], Awaitable[str]],
        outbox: Outbox,
        delete: Callable[[int, int], Awaitable[None]],
        events: EventLog,
        locale: Locale,
        people: Mapping[int, str],
        *,
        finder: Finder | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.store, self.conn = store, store.conn
        self.attempt = attempt  # does what was given work? "ok", "refused" or "failed" (ModuleHub.try_link)
        self.outbox, self.say = outbox, outbox.enqueue_text  # a key, a chat and Core's own text
        self.delete = delete
        self.events = events
        self.locale = locale
        self.finder = finder  # which server a mailbox is at
        self.people = people  # a member's Telegram id, which is their chat's too -> who they are
        self.clock = clock
        self.words = frozenset().union(*(load_locale(code).cancel_words for code in available_locales()))
        self._trying: set[str] = set()
        self._searching: set[str] = set()  # the asks whose server is looked for
        self._tasks: set[asyncio.Task[None]] = set()  # kept till they end: the loop holds tasks only weakly

    # --- the wait ---

    def ask(self, person_id: str, chat_id: int, module_id: str, plain: Mapping[str, str]) -> str:
        """From now on this person's next message is the secret. What the model is told."""
        module = self.store.get(module_id)
        if module is None or module.connect is None:
            raise ValueError("no module that links")
        secret = module.connect.secret
        self._open(person_id, chat_id, module_id, plain, secret)
        return (
            f"What to ask for: {secret.help}. Ask the person to send it here as their next message, alone. "
            "You will not see it. Klepa's own message then says whether it worked. They have "
            f"{WAIT_SECONDS / 60:.0f} minutes; to leave it they write: {self.locale.cancel_words[0]}."
        )

    def ask_server(self, person_id: str, chat_id: int, module_id: str, address: str, named: str | None) -> str:
        """Looks for the mailbox's server, and then asks the person about it. `named`: the server they wrote."""
        module = self.store.get(module_id)
        if module is None or module.connect is None:
            raise ValueError("no module that links")
        self._own_chat(person_id, chat_id)
        if (there := self._asked_already(person_id, module_id, address, named)) is not None:
            return there
        ask = secrets.token_hex(8)
        state = {"ask": ask, "pressed": False, "service": "other"}
        secret = replace(module.connect.secret, pattern=ANY_LETTERS)
        self._open(person_id, chat_id, module_id, {"address": address, STATE: state}, secret)
        self._searching.add(ask)
        self._later(self._find(person_id, ask, address, named))
        return (
            "Klepa's own messages do the rest: they ask about the mailbox's server, and then for the password, which "
            "you will not see. Add one short line at most, and ask for nothing. If no question comes within a minute, "
            "the person should ask again."
        )

    def _asked_already(self, person_id: str, module_id: str, address: str, named: str | None) -> str | None:
        """What the model is told when it asks for the same once more, as after "one moment": the person's question and
        their Yes stay as they are."""
        if person_id in self._trying:
            return "The password they sent is being tried right now. Klepa's own message says how it went."
        wait = self._wait(person_id)
        state = None if wait is None or _is_over(wait, self.clock()) else _state(wait)
        if wait is None or state is None or wait["module_id"] != module_id:
            return None
        plain = _plain(wait)
        if plain["address"].casefold() != address.casefold() or named not in (None, _host(plain.get("server", ""))):
            return None
        if state["pressed"]:
            return (
                "They said yes already, and Klepa's own message told them how to get the password. They send it "
                f"alone in a message. To leave it they write: {self.locale.cancel_words[0]}."
            )
        if "server" in plain:
            return (
                "The question is in the chat already, with its buttons: they press Yes or No there. If they do not see "
                f"it, they write {self.locale.cancel_words[0]}, and then ask anew."
            )
        if state["ask"] in self._searching:
            return "The server is being looked for right now. Klepa's own message comes within a minute."
        return None

    def last_address(self, person_id: str, module_id: str) -> str | None:
        """The address of their last ask, of a day at most: they wrote it themselves then."""
        wait = self._wait(person_id)
        if wait is None or wait["module_id"] != module_id or _state(wait) is None:
            return None
        if self.clock() > _end(wait) + LATE_SECONDS:
            return None
        return _plain(wait).get("address")

    def _own_chat(self, person_id: str, chat_id: int) -> None:
        if self.people.get(chat_id) != person_id:
            raise ToolRefused("That works only in the person's own chat with Klepa.", reason="module link chat")

    def _open(self, person_id: str, chat_id: int, module_id: str, plain: Mapping[str, Any], secret: Field) -> None:
        self._own_chat(person_id, chat_id)
        now = self.clock()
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

    # --- the server of a mailbox ---

    async def _find(self, person_id: str, ask: str, address: str, named: str | None) -> None:
        try:
            found = Ending("later") if self.finder is None else await self.finder.find(address, named)
        except Exception as exc:  # whatever it was, the person waits for a word
            log.warning("looking for a mail server failed: %s", type(exc).__name__)
            found = Ending("later")
        finally:
            self._searching.discard(ask)
        wait = self._asked(person_id, ask)
        if wait is None:  # it is over, or they asked anew
            return
        key, chat = f"link_server:{ask}", int(wait["chat_id"])
        if isinstance(found, Ending):
            self.conn.execute("UPDATE module_link_wait SET ended_at = ? WHERE person_id = ?", (self.clock(), person_id))
            text = self.locale.text(f"link_server_{found.kind}")
            self.say(key, chat, text.format(address=address, near=found.near, domain=address.rpartition("@")[2]))
        else:
            self._ask_about(wait, found, key)
        self.events.log("module_link_server", {"person": person_id, "found": _kind_of(found)})

    def _ask_about(self, wait: sqlite3.Row, found: Found, key: str) -> None:
        plain = json.loads(wait["plain"])
        service, chat, until = service_named(found.service), int(wait["chat_id"]), self.clock() + WAIT_SECONDS
        plain |= {"server": found.server, "login": found.login}
        plain[STATE]["service"] = service.name
        secret = replace(_secret(wait), pattern=service.pattern or ANY_WORD)
        buttons = [(secrets.token_hex(16), choice) for choice in ("yes", "no")]
        row = [
            {"text": self.locale.text(f"link_server_{choice}"), "callback_data": callback_data(button)}
            for button, choice in buttons
        ]
        text = self.locale.text("link_server_known" if found.known else "link_server_guess").format(
            address=plain["address"], server=_host(found.server)
        )
        with transaction(self.conn):
            self.conn.execute(
                "UPDATE module_link_wait SET plain = ?, asks_for = ?, until = ? WHERE person_id = ?",
                (json.dumps(plain), json.dumps(asdict(secret)), until, wait["person_id"]),
            )
            self.outbox.enqueue_text(key, chat, text, reply_markup={"inline_keyboard": [row]})
            for button, choice in buttons:
                self.conn.execute(
                    "INSERT INTO button_action(id, action, chat_id, outbound_key, expires_at) VALUES (?, ?, ?, ?, ?)",
                    (button, f"{SERVER_ACTION}{choice}:{plain[STATE]['ask']}", chat, key, until),
                )

    def pressed(self, button: sqlite3.Row, person_id: str | None) -> bool:
        """Yes or No to a server. False: the question is over, and the press does nothing."""
        choice, _, ask = str(button["action"]).removeprefix(SERVER_ACTION).partition(":")
        wait = None if person_id is None else self._asked(person_id, ask)
        if wait is None or choice not in ("yes", "no"):
            return False
        plain, key, chat = json.loads(wait["plain"]), str(button["outbound_key"]), int(wait["chat_id"])
        if plain[STATE]["pressed"] or self.clock() > wait["until"]:
            return False
        now = self.clock()
        plain[STATE]["pressed"] = choice == "yes"
        with transaction(self.conn):
            self.conn.execute(
                "UPDATE button_action SET used_at = ? WHERE outbound_key = ? AND used_at IS NULL", (str(now), key)
            )
            self.conn.execute(
                # what they sent before the press is not the password, though it may come after it
                "UPDATE module_link_wait SET plain = ?, asked_at = ?, until = ?, ended_at = ? WHERE person_id = ?",
                (json.dumps(plain), now, now + WAIT_SECONDS, None if choice == "yes" else now, person_id),
            )
            if choice == "yes":
                text = self.locale.text(f"link_steps_{plain[STATE]['service']}")
                text = text.format(word=self.locale.cancel_words[0])
            else:
                text = self.locale.text("link_server_dropped")
            self.outbox.enqueue_text(f"{key}:{choice}", chat, text)
        self.outbox.retire_buttons(key, chat, str(button["id"]))
        self.events.log("module_link_pressed", {"person": person_id, "choice": choice})
        return True

    def _asked(self, person_id: str, ask: str) -> sqlite3.Row | None:
        """Their wait, when it is still open and of this very ask."""
        wait = self._wait(person_id)
        state = None if wait is None or wait["ended_at"] is not None else _state(wait)
        return wait if state is not None and state["ask"] == ask else None

    # --- what waits ---

    def waiting(self) -> list[dict[str, Any]]:
        """For the plugin, which holds back the same messages while Core is down. Times in whole seconds."""
        found = []
        for wait in self.conn.execute("SELECT * FROM module_link_wait ORDER BY person_id"):
            late, state = _end(wait) + LATE_SECONDS, _state(wait)
            if state is not None and _is_over(wait, self.clock()) and (not state["pressed"] or self._done(wait, state)):
                continue  # nothing more is caught then
            if late >= self.clock():
                found.append(
                    {
                        "chat": int(wait["chat_id"]),
                        "since": math.floor(wait["since"]),
                        "asked": math.floor(wait["asked_at"]),
                        "until": math.floor(_end(wait)),
                        "late": math.floor(late),
                        "pattern": ANY_LETTERS if state and not state["pressed"] else _secret(wait).pattern,
                        **({} if state is None else {"pressed": state["pressed"], "form": _form(state)}),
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
        secret, state = _secret(wait), _state(wait)
        now = wait["ended_at"] is None and int(wait["asked_at"]) <= sent <= wait["until"]
        if now and text.strip().strip(".!?\u2026").strip().casefold() in self.words:
            return "stop"
        if state is not None:
            late = int(wait["since"]) <= sent <= _end(wait) + LATE_SECONDS
            return self._kind_of_mail(wait, state, text, sent, now=now, late=late)
        matches = secret.taken(text) is not None
        if now:
            if matches:
                return "secret"
            return "mistyped" if looks_mistyped(text) or secret.among(text, anywhere=True) else None
        matches = matches or secret.among(text, anywhere=False)
        return "late" if matches and int(wait["since"]) <= sent <= _end(wait) + LATE_SECONDS else None

    def _kind_of_mail(
        self, wait: sqlite3.Row, state: Mapping[str, Any], text: str, sent: float, *, now: bool, late: bool
    ) -> str | None:
        """The same for a mailbox: nothing is taken before Yes, and a password may look like any word. So of what comes
        too early or too late only what can hardly be anything else is kept from the model."""
        secret, by_word = _secret(wait), _form(state) == "word"
        if self._done(wait, state):
            values = self.store.linked(wait["module_id"], wait["person_id"]) or {}
            return "late" if spaced(text).strip() == values.get(secret.name) else None  # sent twice
        matches = is_word(text) if by_word else secret.taken(text) is not None
        before = wait["ended_at"] is None and int(wait["since"]) <= sent < int(wait["asked_at"])
        if not state["pressed"] or before:
            letters = replace(secret, pattern=ANY_LETTERS).taken(text) is not None
            return "early" if (now or before) and (letters or is_mixed(text)) else None
        if now and matches:
            return "secret"
        if now and by_word:
            return "mistyped" if holds_mixed(text) else None
        if now:
            return "mistyped" if looks_mistyped(text) or secret.among(text, anywhere=True) else None
        return "late" if late and (is_mixed(text) if by_word else matches) else None

    def _done(self, wait: sqlite3.Row, state: Mapping[str, Any]) -> bool:
        """Linked, being tried, or left by the person: no password is on its way any more."""
        if state.get("done") or wait["person_id"] in self._trying:
            return True
        return wait["ended_at"] is not None and self.store.linked(wait["module_id"], wait["person_id"]) is not None

    def _take(self, wait: sqlite3.Row, kind: str, text: str, chat: int, message_id: int) -> None:
        person_id, module_id = str(wait["person_id"]), str(wait["module_id"])
        if kind == "secret":
            kind = self._still(wait)
        if kind == "secret":
            secret = _secret(wait)
            values = {**_plain(wait), secret.name: spaced(text).strip()}
            self.store.link(module_id, person_id, values)
        with transaction(self.conn):
            self.conn.execute(
                "INSERT INTO module_secret_message(chat_id, message_id, at) VALUES (?, ?, ?)",
                (chat, message_id, self.clock()),
            )
            if kind in ("secret", "stop", "gone", "changed"):
                self.conn.execute(
                    "UPDATE module_link_wait SET ended_at = ? WHERE person_id = ?", (self.clock(), person_id)
                )
            if kind == "stop":
                self._finish(wait)
        self.events.log("module_link_message", {"module": module_id, "person": person_id, "kind": kind})
        if kind == "secret":
            self._trying.add(person_id)
            self._later(self._try(wait, chat, message_id))
        elif kind == "stop":
            self.say(f"link:{chat}:{message_id}", chat, self.locale.text("link_stopped"))
        elif kind == "late" and self._sent_twice(wait):
            self._later(self._answer(chat, message_id, None))
        else:
            self._later(self._answer(chat, message_id, self._said(wait, f"link_{kind}")))

    def _sent_twice(self, wait: sqlite3.Row) -> bool:
        """Nothing is said of it then."""
        state = _state(wait)
        return str(wait["person_id"]) in self._trying if state is None else self._done(wait, state)

    def _finish(self, wait: sqlite3.Row) -> None:
        """Of a mailbox's ask: nothing more is waited for, late ones too."""
        if (state := _state(wait)) is not None:
            self.conn.execute(
                "UPDATE module_link_wait SET plain = json_set(plain, ?, json('true')) "
                "WHERE person_id = ? AND json_extract(plain, ?) = ?",
                (f"$.{STATE}.done", wait["person_id"], f"$.{STATE}.ask", state["ask"]),
            )

    def _still(self, wait: sqlite3.Row) -> str:
        """secret, when the person still has the module and it still asks for the same; else gone or changed."""
        module = next((one for one in self.store.of(wait["person_id"]) if one.id == wait["module_id"]), None)
        if module is None or module.connect is None:
            return "gone"
        names = {*_plain(wait), _secret(wait).name} - ({"server", "login"} if module.connect.server else set())
        same = names == set(module.connect.names) and bool(module.connect.server) == (_state(wait) is not None)
        return "secret" if same else "changed"

    # --- after it, in the background: a dispatch has five seconds ---

    async def _answer(self, chat: int, message_id: int, text: str | None, *, gone: str | None = None) -> None:
        """`gone`: what to say instead when the message is out of the chat."""
        deleted = await self._delete(chat, message_id)
        parts = [
            gone if deleted and gone is not None else text,
            None if deleted else self.locale.text("link_delete_it"),
        ]
        if said := "\n\n".join(part for part in parts if part is not None):
            self.say(f"link:{chat}:{message_id}", chat, said)

    async def _try(self, wait: sqlite3.Row, chat: int, message_id: int) -> None:
        person_id, module_id = str(wait["person_id"]), str(wait["module_id"])
        try:
            gone = self.locale.text("link_secret_deleted")
            await self._answer(chat, message_id, self.locale.text("link_secret"), gone=gone)
            outcome = await self.attempt(module_id, person_id)
            if outcome != "ok":
                self.store.unlink(module_id, person_id)
                now = self.clock()
                self.conn.execute(  # it waits again, unless they were asked for something else meanwhile
                    "UPDATE module_link_wait SET ended_at = NULL, until = ? "
                    "WHERE person_id = ? AND module_id = ? AND asked_at = ? AND ended_at IS NOT NULL",
                    (now + WAIT_SECONDS, person_id, module_id, wait["asked_at"]),
                )
            else:
                self._finish(wait)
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
        module, state, plain = self.store.get(str(wait["module_id"])), _state(wait), _plain(wait)
        asked_for = _secret(wait).said(self.locale.code)
        if state is not None:
            asked_for = self.locale.text(f"link_help_{state['service']}")
            if key == "link_refused" and state["service"] == "other":
                key = "link_refused_mail_other"
            elif key in ("link_ok", "link_refused"):
                key += "_mail"
        return self.locale.text(key).format(
            title=wait["module_id"] if module is None else module.title,
            help=asked_for,
            server=_host(plain.get("server", "")),
            login=plain.get("login", ""),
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


def _is_over(wait: sqlite3.Row, now: float) -> bool:
    return wait["ended_at"] is not None or now > float(wait["until"])


def _secret(wait: sqlite3.Row) -> Field:
    return Field(**json.loads(wait["asks_for"]))


def _state(wait: sqlite3.Row) -> dict[str, Any] | None:
    """How far the ask for a mailbox is: ask, pressed, service, and done at its end. None for any other account."""
    state: dict[str, Any] | None = json.loads(wait["plain"]).get(STATE)
    return state


def _plain(wait: sqlite3.Row) -> dict[str, str]:
    return {name: value for name, value in json.loads(wait["plain"]).items() if name != STATE}


def _form(state: Mapping[str, Any]) -> str:
    return "word" if service_named(state["service"]).pattern is None else "pattern"


def _host(server: str) -> str:
    return server.removesuffix(f":{PORT}")


def _kind_of(found: Found | Ending) -> str:
    return found.kind if isinstance(found, Ending) else found.service
