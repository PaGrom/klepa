"""A person links an account to a module (#635). They are asked for the secret, and their next message is Core's
alone: it is taken at the dispatch, before anything of it is written, stored in a file of its own, deleted from the chat
and tried. What Core says of it is fixed text, as no model sees that message.

A secret that comes late is caught too, for a day after any wait. A message counts by when it was sent.

For a mailbox (#880) Core first finds the server of the address and asks the person about it. Their press on Yes is the
permission, for that address and that server alone; before it no password is taken, and Core itself says how to get one.
An address the person did not write themselves is on a button first, and nothing is looked up before they press it.

While a secret is waited for, a picture or a file is not opened either: people send a picture of the password (#890).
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
from .accounts import MOST
from .bundle import ANY_WORD, Field, spaced
from .linkwords import standing, unmarked, wrong
from .mailserver import LETTERS, LETTERS_LONG, PORT, Ending, Finder, Found, letters, service_named
from .store import ModuleStore

WAIT_SECONDS = 1800.0
LATE_SECONDS = 86_400.0
MISTYPED_CHARS = 100
OFFERS = 3  # addresses the model may propose, one after another, before the person writes it themselves
# #985: the model's words after such a message said it again, or came too late. OpenClaw ends a turn without a message
# at a whole answer of NO_REPLY, in a private chat too
SAID_BY_KLEPA = (
    "Klepa's own message to the person {what}, and says all there is to say. In this turn say nothing of the "
    "linking, not beside another answer either. If they asked for something else too, answer that. If not, your whole "
    "answer is exactly NO_REPLY, and they get no second message."
)
STATE = "_ask"  # how far it is, kept beside what the person gave: no field may be called so
NUMBER = "_number"  # of the account that what they sent was stored as (#1173): "the link" of an ask is this one alone
TRIES = "_tries"  # and what was wrong with each message, by code: how many times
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
        attempt: Callable[[str, str, int], Awaitable[str]],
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
        if (there := self._asked_already(person_id, module_id, address, named, typed=True)) is not None:
            return there
        state = _new_ask() | {"named": named}
        self._open(person_id, chat_id, module_id, {"address": address, STATE: state}, module.connect.secret)
        self._search(person_id, state["ask"], address, named)
        return SAID_BY_KLEPA.format(what="asks about the mailbox's server, or says why it cannot go on")

    def offer_address(
        self, person_id: str, chat_id: int, module_id: str, address: str, named: str | None, wrong: str | None = None
    ) -> str:
        """An address the model put right: the person did not write it, so a button of Core's carries it, and until
        their press nothing is looked up. `wrong`: the slip in what they wrote, when Core sees one too. What the model
        is told."""
        module = self.store.get(module_id)
        if module is None or module.connect is None:
            raise ValueError("no module that links")
        self._own_chat(person_id, chat_id)
        if (there := self._asked_already(person_id, module_id, address, named, typed=False)) is not None:
            return there
        before = self._wait(person_id)
        state = None if before is None or _is_over(before, self.clock()) else _state(before)
        if state is not None and state["pressed"]:  # nobody but they takes their Yes back
            raise ToolRefused(
                "They said yes to another address, and its password is waited for. To change the address they must "
                "write it themselves, the whole of it.",
                reason="module link words",
            )
        if before is not None and state is not None and _plain(before)["address"]:  # one they wrote is asked about
            return (
                "Klepa's question is in the chat already, about the address they wrote themselves, or comes within a "
                "minute. If that address is wrong, they write the right one, the whole of it."
            )
        offers = 1 if state is None else int(state.get("offers", 1)) + 1
        if offers > OFFERS:
            raise ToolRefused(
                "None of the addresses was right. They must write it themselves, the whole of it.",
                reason="module link words",
            )
        state = _new_ask() | {"offered": address, "named": named, "offers": offers}
        self._open(person_id, chat_id, module_id, {"address": "", STATE: state}, module.connect.secret)
        wait = self._wait(person_id)
        assert wait is not None
        text = self.locale.text("link_address_slip" if wrong else "link_address_ask")
        self._ask_address(wait, text.format(address=address, wrong=wrong))
        return SAID_BY_KLEPA.format(what="asks about this address, with a button that carries it")

    def _asked_already(
        self, person_id: str, module_id: str, address: str, named: str | None, *, typed: bool
    ) -> str | None:
        """What the model is told when it asks for the same once more, as after "one moment": the person's question and
        their Yes stay as they are."""
        if person_id in self._trying:
            return "The password they sent is being tried right now. Klepa's own message says how it went."
        wait = self._wait(person_id)
        state = None if wait is None or _is_over(wait, self.clock()) else _state(wait)
        if wait is None or state is None or wait["module_id"] != module_id:
            return None
        plain, offered = _plain(wait), state.get("offered")
        if offered:  # when they write the address on the button themselves, that is as good as a press
            same = address.casefold() == (plain["address"] if typed else offered).casefold()
            if not same or named not in (None, state.get("named")):
                return None
            return (
                "The question is in the chat already, with a button that carries the right address: one press is "
                "enough. If they mean another one, they write it themselves."
            )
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
        return _plain(wait).get("address") or None

    def standing(self, person_id: str, module_id: str) -> str | None:
        """Where the linking stands, for the model, which sees none of its messages."""
        wait, now = self._wait(person_id), self.clock()
        if wait is None or wait["module_id"] != module_id or now > _end(wait) + LATE_SECONDS:
            return None
        module = self.store.get(module_id)
        return standing(
            module_id if module is None else module.title,
            f"{module_id}_link",
            _state(wait),
            json.loads(wait["plain"]).get(TRIES, {}),
            left=wait["until"] - now,
            trying=person_id in self._trying,
            searching=(_state(wait) or {}).get("ask") in self._searching,
            ended=wait["ended_at"] is not None,
            cancel=self.locale.cancel_words[0],
        )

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

    def _search(self, person_id: str, ask: str, address: str, named: str | None) -> None:
        self._searching.add(ask)
        self._later(self._find(person_id, ask, address, named))

    async def resume(self) -> None:
        """At Core's start: the searches that its stop ended. The model said nothing beside the question that was to
        come (#985), so without it the person would hear nothing at all. And a try of a further account that it cut off:
        what they sent is gone (`Accounts.tidy_accounts`), so they are asked for it again."""
        for wait in self.conn.execute("SELECT * FROM module_link_wait WHERE ended_at IS NOT NULL").fetchall():
            self._again(wait)
        for wait in self.conn.execute("SELECT * FROM module_link_wait WHERE ended_at IS NULL").fetchall():
            plain, state = json.loads(wait["plain"]), _state(wait)
            if state is None or state["pressed"] or state.get("offered") or "server" in plain:
                continue
            if state["ask"] not in self._searching and not _is_over(wait, self.clock()):
                self._search(str(wait["person_id"]), state["ask"], plain["address"], state.get("named"))

    def _again(self, wait: sqlite3.Row) -> None:
        number, now, person_id = _number(wait), self.clock(), str(wait["person_id"])
        if number is None or (_state(wait) or {}).get("done") or now > _end(wait) + LATE_SECONDS:
            return
        if self.store.linked(wait["module_id"], person_id, number) is not None or self._still(wait) != "secret":
            return
        if self.store.ended(wait["module_id"], person_id, number):  # it was linked, and they unlinked it since
            return
        with transaction(self.conn):
            self.conn.execute(
                "UPDATE module_link_wait SET ended_at = NULL, until = ?, plain = json_remove(plain, ?) "
                "WHERE person_id = ?",
                (now + WAIT_SECONDS, f"$.{NUMBER}", person_id),
            )
            key = f"link_again:{person_id}:{int(wait['asked_at'])}:{int(now)}"
            self.say(key, int(wait["chat_id"]), self._said(wait, "link_failed"))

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
        if not isinstance(found, Ending):
            self._ask_about(wait, found, key)
        else:
            text = self.locale.text(f"link_server_{found.kind}")
            text = text.format(address=address, near=found.near, domain=address.rpartition("@")[2])
            plain = json.loads(wait["plain"])
            plain[STATE] |= {"offered": found.near} if found.near else {"ending": found.kind}
            if found.near:
                self._ask_with_buttons(wait, plain, key, text, {"address": found.near})
            else:
                with transaction(self.conn):  # both or neither: what is not said is looked for again (`resume`)
                    self.conn.execute(
                        "UPDATE module_link_wait SET plain = ?, ended_at = ? WHERE person_id = ?",
                        (json.dumps(plain), self.clock(), person_id),
                    )
                    self.say(key, chat, text)
        self.events.log("module_link_server", {"person": person_id, "found": _kind_of(found)})

    def _ask_about(self, wait: sqlite3.Row, found: Found, key: str) -> None:
        plain = json.loads(wait["plain"])
        plain |= {"server": found.server, "login": found.login}
        plain[STATE]["service"] = found.service
        text = self.locale.text("link_server_known" if found.known else "link_server_guess").format(
            address=plain["address"], server=_host(found.server)
        )
        self._ask_with_buttons(
            wait, plain, key, text, {choice: self.locale.text(f"link_server_{choice}") for choice in ("yes", "no")}
        )

    def _ask_address(self, wait: sqlite3.Row, text: str) -> None:
        """The address that was offered, whole, on a button."""
        now = self._wait(str(wait["person_id"]))
        assert now is not None
        plain = json.loads(now["plain"])
        key = f"link_server:{plain[STATE]['ask']}"
        self._ask_with_buttons(now, plain, key, text, {"address": plain[STATE]["offered"]})

    def _ask_with_buttons(
        self, wait: sqlite3.Row, plain: dict[str, Any], key: str, text: str, labels: Mapping[str, str]
    ) -> None:
        chat, until = int(wait["chat_id"]), self.clock() + WAIT_SECONDS
        buttons = [(secrets.token_hex(16), choice) for choice in labels]
        row = [{"text": labels[choice], "callback_data": callback_data(button)} for button, choice in buttons]
        with transaction(self.conn):
            self.conn.execute(
                "UPDATE module_link_wait SET plain = ?, until = ? WHERE person_id = ?",
                (json.dumps(plain), until, wait["person_id"]),
            )
            self.outbox.enqueue_text(key, chat, text, reply_markup={"inline_keyboard": [row]})
            for button, choice in buttons:
                self.conn.execute(
                    "INSERT INTO button_action(id, action, chat_id, outbound_key, expires_at) VALUES (?, ?, ?, ?, ?)",
                    (button, f"{SERVER_ACTION}{choice}:{plain[STATE]['ask']}", chat, key, until),
                )

    def pressed(self, button: sqlite3.Row, person_id: str | None) -> bool:
        """Yes or No to a server, or the address on the button. False: the question is over, and the press does
        nothing."""
        choice, _, ask = str(button["action"]).removeprefix(SERVER_ACTION).partition(":")
        wait = None if person_id is None else self._asked(person_id, ask)
        if person_id is None or wait is None or choice not in ("yes", "no", "address"):
            return False
        plain, key, chat = json.loads(wait["plain"]), str(button["outbound_key"]), int(wait["chat_id"])
        if plain[STATE]["pressed"] or self.clock() > wait["until"]:
            return False
        now = self.clock()
        if choice == "address":
            offered, state = plain[STATE], _new_ask() | {"named": plain[STATE].get("named")}
            with transaction(self.conn):
                self.conn.execute("UPDATE button_action SET used_at = ? WHERE id = ?", (str(now), button["id"]))
                self.conn.execute(
                    "UPDATE module_link_wait SET plain = ?, until = ? WHERE person_id = ?",
                    (json.dumps({"address": offered["offered"], STATE: state}), now + WAIT_SECONDS, person_id),
                )
            self.outbox.retire_buttons(key, chat, str(button["id"]))
            self.events.log("module_link_pressed", {"person": person_id, "choice": choice})
            self._search(person_id, state["ask"], offered["offered"], offered.get("named"))
            return True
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
            trying = wait["person_id"] in self._trying  # should Core stop now, nobody knows yet how it went
            if (
                not trying
                and state is not None
                and _is_over(wait, self.clock())
                and (not state["pressed"] or self._done(wait, state))
            ):
                continue  # nothing more is caught then
            if late >= self.clock():
                found.append(
                    {
                        "chat": int(wait["chat_id"]),
                        "since": math.floor(wait["since"]),
                        "asked": math.floor(wait["asked_at"]),
                        "until": math.floor(wait["until"] if trying else _end(wait)),
                        "late": math.floor(late),
                        "pattern": _secret(wait).pattern,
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
        caller's: Core then has not taken the message at all. `typed`: the words as Telegram sent them, if known;
        `text` has the marks of their formatting in it. `typed_in`: the message they stand in, of an album."""
        chat, message_id, text = as_id(facts.get("chat_id")), as_id(facts.get("message_id")), facts.get("text")
        person_id = self.people.get(as_id(facts.get("sender_id")) or 0)
        if chat is None or message_id is None or person_id is None or not isinstance(text, str):
            return False
        if self.took(facts):
            return True  # OpenClaw brings it again
        wait = self._wait(person_id)
        if wait is None or wait["chat_id"] != chat:
            return False
        typed, typed_in = facts.get("typed"), as_id(facts.get("typed_in")) or message_id
        text = typed if isinstance(typed, str) else unmarked(text)
        date = facts.get("date")
        sent = date // 1000 if isinstance(date, int) and not isinstance(date, bool) else self.clock()
        kind = self._kind(wait, text, sent)
        if facts.get("media") is True or facts.get("files"):
            kind = self._kind_of_file(wait, kind, text, sent, facts.get("files"))
        if kind is None:
            return False
        try:
            self._take(wait, kind, text, chat, message_id, typed_in, facts.get("files"))
        except Exception as exc:  # it may hold the secret, and so may the error's text
            log.warning("taking what a person linked failed: %s", type(exc).__name__)
            with contextlib.suppress(sqlite3.Error):
                self.conn.execute(
                    "INSERT OR IGNORE INTO module_secret_message(chat_id, message_id, at) VALUES (?, ?, ?)",
                    (chat, message_id, self.clock()),
                )
            if kind == "file":  # it may be something else: never deleted
                self.say(f"link:{chat}:{message_id}", chat, self.locale.text("link_not_taken"))
            else:
                self._later(self._answer(chat, typed_in, self.locale.text("link_not_taken")))
        return True

    def _kind_of_file(self, wait: sqlite3.Row, kind: str | None, text: str, sent: float, files: object) -> str | None:
        """What a message with a file is, by the `kind` of the words under it. The secret itself may stand there; any
        other is "file" while a secret is waited for or tried: a picture of it would be read and remembered. A voice
        note is not: a person asks by it."""
        state = _state(wait)
        if kind in ("secret", "early", "late") and (state is None or letters(text) is not None):
            return kind
        if (
            isinstance(files, list)
            and files
            and all(isinstance(one, dict) and one.get("kind") == "audio" for one in files)
        ):
            return None
        if state is not None and not state["pressed"]:
            return None
        # by when it was sent: a large one may come after the password that worked
        over = sent > wait["until"] if wait["ended_at"] is None else sent >= wait["ended_at"]
        now = int(wait["asked_at"]) <= sent and not over
        return "file" if now or wait["person_id"] in self._trying else None

    def _kind(self, wait: sqlite3.Row, text: str, sent: float) -> str | None:
        """What a message is to this wait: secret, mistyped, stop, late, or None, an ordinary one."""
        secret, state = _secret(wait), _state(wait)
        now = wait["ended_at"] is None and int(wait["asked_at"]) <= sent <= wait["until"]
        if now and self._is_cancel(text):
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
        trying = wait["person_id"] in self._trying
        matches = is_word(text) if by_word else letters(text, any_groups=now or trying) is not None
        if trying and matches:
            return "late"  # another one while the first is tried: that one's answer says the rest
        if trying:
            return "mistyped" if not self._is_cancel(text) and _has_slip(secret, text, by_word) else None
        if self._done(wait, state):
            known = self.store.accounts(wait["module_id"], wait["person_id"]).values()
            return "late" if _given(state, text) in {one.get(secret.name) for one in known} else None  # sent twice
        before = wait["ended_at"] is None and int(wait["since"]) <= sent < int(wait["asked_at"])
        if not state["pressed"] or before:
            return "early" if (now or before) and (letters(text) is not None or is_mixed(text)) else None
        if now and matches:
            return "secret"
        if now:
            return "mistyped" if _has_slip(secret, text, by_word) else None
        return "late" if late and (is_mixed(text) if by_word else matches) else None

    def _is_cancel(self, text: str) -> bool:
        return text.strip().strip(".!?\u2026").strip().casefold() in self.words

    def _done(self, wait: sqlite3.Row, state: Mapping[str, Any]) -> bool:
        """Linked, being tried, or left by the person: no password is on its way any more."""
        if state.get("done") or wait["person_id"] in self._trying:
            return True
        number = _number(wait)
        there = number is not None and self.store.linked(wait["module_id"], wait["person_id"], number) is not None
        return wait["ended_at"] is not None and there

    def _take(
        self, wait: sqlite3.Row, kind: str, text: str, chat: int, message_id: int, typed_in: int, files: object
    ) -> None:
        person_id, module_id, state = str(wait["person_id"]), str(wait["module_id"]), _state(wait)
        secret, why = _secret(wait), kind if kind in ("early", "file") else None
        if kind == "secret":
            kind = self._still(wait)
        if kind == "secret":
            number = self.store.free_number(module_id, person_id)
            self.conn.execute(  # first: were Core stopped at the next line, it knows whose the file is
                "UPDATE module_link_wait SET plain = json_set(plain, ?, ?) WHERE person_id = ?",
                (f"$.{NUMBER}", number, person_id),
            )
            self.store.link(module_id, person_id, {**_plain(wait), secret.name: _given(state, text)}, number)
        elif kind == "mistyped":
            why = wrong(text, None if state is None else service_named(state["service"]), secret)
        with transaction(self.conn):
            self.conn.execute(
                "INSERT INTO module_secret_message(chat_id, message_id, at) VALUES (?, ?, ?)",
                (chat, message_id, self.clock()),
            )
            if kind in ("secret", "stop", "gone", "changed", "there", "full"):
                self.conn.execute(
                    "UPDATE module_link_wait SET ended_at = ? WHERE person_id = ?", (self.clock(), person_id)
                )
            if kind == "stop":
                self._finish(wait)
            if why is not None:
                self._note(wait, why)
        said = {"module": module_id, "person": person_id, "kind": kind}
        self.events.log("module_link_message", said if why in (None, kind) else said | {"why": why})
        if kind == "secret":
            self._trying.add(person_id)
            self._later(self._try(wait, chat, typed_in, number))
        elif kind == "stop":
            self.say(f"link:{chat}:{message_id}", chat, self.locale.text("link_stopped"))
        elif kind == "file":  # it may be something else, so it stays in the chat
            self.say(f"link:{chat}:{message_id}", chat, self.file_texts()[_kind_of_all(files)])
        elif kind == "mistyped" and state is not None and why is not None:
            text, gone = self._refusal(state, why)
            self._later(self._answer(chat, typed_in, text, gone=gone))
        elif kind == "late" and self._sent_twice(wait):
            self._later(self._answer(chat, typed_in, None))
        else:
            self._later(self._answer(chat, typed_in, self._said(wait, f"link_{kind}")))

    def file_texts(self) -> dict[str, str]:
        """Of what came while a secret is waited for, by OpenClaw's kind of file. The plugin says the same with Core
        down."""
        keys = {"image": "link_file_picture", "document": "link_file", "other": "link_file_other"}
        return {kind: self.locale.text(key).format(word=self.locale.cancel_words[0]) for kind, key in keys.items()}

    def _refusal(self, state: Mapping[str, Any], why: str) -> tuple[str, str]:
        """What was wrong with it, never repeating a word of it; and the same when it is out of the chat."""
        kind, _, count = why.partition(":")
        reason = self.locale.text(f"link_wrong_{kind}").format(count=count, needed=LETTERS_LONG)
        again = self.locale.text("link_wrong_again").format(word=self.locale.cancel_words[0])
        if _form(state) != "word":  # elsewhere a capital is another letter
            again = f"{self.locale.text('link_wrong_capitals')} {again}"
        return f"{reason}\n\n{again}", f"{reason} {self.locale.text('link_wrong_gone')}\n\n{again}"

    def _note(self, wait: sqlite3.Row, why: str) -> None:
        """One more message that was no good, for the model's questions: its code alone, the newest kind last."""
        now = self._wait(str(wait["person_id"]))
        if now is None or (now["module_id"], now["asked_at"]) != (wait["module_id"], wait["asked_at"]):
            return  # they were asked anew meanwhile
        plain = json.loads(now["plain"])
        tries = plain.setdefault(TRIES, {})
        tries[why] = tries.pop(why, 0) + 1
        self.conn.execute(
            "UPDATE module_link_wait SET plain = ? WHERE person_id = ?", (json.dumps(plain), now["person_id"])
        )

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
        """secret, when the person still has the module and it still asks for the same; else gone or changed. Or there,
        when that very account is linked by now, or full, when they have as many as may be."""
        module = next((one for one in self.store.of(wait["person_id"]) if one.id == wait["module_id"]), None)
        if module is None or module.connect is None:
            return "gone"
        names = {*_plain(wait), _secret(wait).name} - ({"server", "login"} if module.connect.server else set())
        same = names == set(module.connect.names) and bool(module.connect.server) == (_state(wait) is not None)
        if same and module.connect.several and self.store.has(module.id, wait["person_id"], _plain(wait)):
            return "there"
        if same and len(self.store.accounts(module.id, wait["person_id"])) >= MOST:
            return "full"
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

    async def _try(self, wait: sqlite3.Row, chat: int, message_id: int, number: int) -> None:
        person_id, module_id = str(wait["person_id"]), str(wait["module_id"])
        try:
            gone = self.locale.text("link_secret_deleted")
            await self._answer(chat, message_id, self.locale.text("link_secret"), gone=gone)
            outcome = await self.attempt(module_id, person_id, number)
            if outcome != "ok":
                self.store.drop_try(module_id, person_id, number)
                now = self.clock()
                self.conn.execute(  # it waits again, unless they were asked for something else meanwhile
                    "UPDATE module_link_wait SET ended_at = NULL, until = ?, plain = json_remove(plain, ?) "
                    "WHERE person_id = ? AND module_id = ? AND asked_at = ? AND ended_at IS NOT NULL",
                    (now + WAIT_SECONDS, f"$.{NUMBER}", person_id, module_id, wait["asked_at"]),
                )
                kind = "server" if _state(wait) is not None else "service"
                self._note(wait, kind if outcome == "refused" else "failed")
            else:
                self.store.worked(module_id, person_id, number)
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
        names = self.store.names(str(wait["module_id"]), str(wait["person_id"])).values()
        if key in ("link_ok", "link_ok_mail") and len(names) > 1:
            key += "_more"
        # where the password is kept as it was typed, the phone's own capital is a likely cause
        capital = key.startswith("link_refused") and state is not None and _form(state) == "word"
        more = "\n\n" + self.locale.text("link_refused_capital") if capital else ""
        return (self.locale.text(key) + more).format(
            title=wait["module_id"] if module is None else module.title,
            help=asked_for,
            server=_host(plain.get("server", "")),
            login=plain.get("login", ""),
            word=self.locale.cancel_words[0],
            address=next(iter(plain.values()), ""),
            accounts=", ".join(names),
            most=MOST,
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
    """What is waited for. Of a mailbox it goes by how far it is, and not by what was stored: an ask may be older than
    this Core."""
    secret, state = Field(**json.loads(wait["asks_for"])), _state(wait)
    if state is None:
        return secret
    return replace(
        secret, pattern=(service_named(state["service"]).pattern or ANY_WORD) if state["pressed"] else LETTERS
    )


def _has_slip(secret: Field, text: str, by_word: bool) -> bool:
    """A mailbox's password with a slip in it, or among other words."""
    if by_word:
        return holds_mixed(text)
    line = " ".join(spaced(text).split())  # the groups may stand in two lines
    return looks_mistyped(line) or secret.among(text, anywhere=True)


def _kind_of_all(files: object) -> str:
    """image or document, when each of them is one; else other. The plugin has the same."""
    kinds = {one.get("kind") if isinstance(one, dict) else None for one in files} if isinstance(files, list) else set()
    return next((kind for kind in ("image", "document") if kinds == {kind}), "other")


def _new_ask() -> dict[str, Any]:
    return {"ask": secrets.token_hex(8), "pressed": False, "service": "other"}


def _given(state: Mapping[str, Any] | None, text: str) -> str:
    """What is kept and tried: an app password of letters in its plain form, any other as it was typed."""
    service = None if state is None else service_named(state["service"])
    plain = None if service is None or service.pattern is None else letters(text, service, any_groups=True)
    return spaced(text).strip() if plain is None else plain


def _state(wait: sqlite3.Row) -> dict[str, Any] | None:
    """How far the ask for a mailbox is: ask, pressed, service; offered, an address on a button, and the server named
    with it; at its end done, or ending, why no server was found. None for any other account."""
    state: dict[str, Any] | None = json.loads(wait["plain"]).get(STATE)
    return state


def _plain(wait: sqlite3.Row) -> dict[str, str]:
    return {name: value for name, value in json.loads(wait["plain"]).items() if name not in (STATE, TRIES, NUMBER)}


def _number(wait: sqlite3.Row) -> int | None:
    number: int | None = json.loads(wait["plain"]).get(NUMBER)
    return number


def _form(state: Mapping[str, Any]) -> str:
    return "word" if service_named(state["service"]).pattern is None else "pattern"


def _host(server: str) -> str:
    return server.removesuffix(f":{PORT}")


def _kind_of(found: Found | Ending) -> str:
    return found.kind if isinstance(found, Ending) else found.service
