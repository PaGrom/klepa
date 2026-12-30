"""Web search is set up in the service chat (#1238). The owner sends Brave's key there and Core alone takes it: before
anything of it is written it is out of the message's way, deleted from the chat and tried with one search. Then a button
for each person. The gateway learns of a key or a person only at its start, so Core starts again by itself when nobody
talks, and says when search is there (docs/architecture.md: Web search).

A key is waited for in the service chat alone. Of the owner's own chat only a text that is nothing but a Brave key is
taken, to delete it: it is never used.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import re
import sqlite3
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import aiohttp

from .aio import sleep_or_stop
from .config import Config, brave_key_stored, load_config, set_web_search
from .db import owner_service_chat, transaction
from .events import EventLog
from .gatekeeper.outbox import Outbox
from .host.adapter import as_id
from .host.runtime import write_private
from .keys import ensure_private_dir
from .modules.bundle import spaced
from .modules.linkwords import unmarked
from .servicebot import SEARCH_ACTION, Rows, ServiceBot
from .telegram.client import BadRequest

ASKED = "web_search_key_asked"  # marks beside the alerts': since when a key is waited for
TRYING = "web_search_key_trying"  # one is being tried: a Core started with this mark does not know how that went
TELL = "web_search_tell"  # a restart was needed: say once that search is there
WAIT_SECONDS = 3 * 3600  # an account with a card takes time
LATE_SECONDS = 86_400  # the plugin's: how long a message may be on its way
CALM_SECONDS = 30.0  # after the last press, for the owner may turn it on for the next person too
PATIENCE_SECONDS = 600.0  # a message without an answer holds the restart no longer: a file may wait a day to be read
TICK_SECONDS = 1.0
DELETE_SECONDS = 3.0  # a stop waits so long for a key's message to be deleted
TRY_URL = "https://api.search.brave.com/res/v1/web/search?q=weather&count=1"
TRY_SECONDS = 20.0

# the plugin reads the same pattern (Waits in index.ts)
KEY = r"(?=[A-Za-z0-9_-]*[A-Za-z])(?=[A-Za-z0-9_-]*[0-9])[A-Za-z0-9_-]{20,200}"
_AMONG = re.compile(rf"(?<![A-Za-z0-9_-]){KEY}(?![A-Za-z0-9_-])")
BRAVES = ("BSA", "bsk_")  # how Brave's own keys begin

log = logging.getLogger(__name__)


def key_in(text: str) -> tuple[str, str] | None:
    """A key in a text: "alone" or "among" other words, and the key. A command holds none: a bind code has the same
    letters."""
    words = spaced(text).strip()
    if words.startswith("/") or (found := _AMONG.search(words)) is None:
        return None
    return ("alone" if found.group() == words else "among"), found.group()


async def try_key(session: aiohttp.ClientSession, key: str) -> str:
    """One harmless search: ok, unknown, refused or failed (Brave's docs, 2026-12-30). Core asks and not the gateway,
    which learns of a key only when it starts."""
    try:
        async with session.get(
            TRY_URL,
            headers={"X-Subscription-Token": key, "Accept": "application/json"},
            timeout=aiohttp.ClientTimeout(total=TRY_SECONDS),
            allow_redirects=False,
        ) as answer:
            status = answer.status
    except (aiohttp.ClientError, TimeoutError, OSError) as exc:
        log.warning("trying the web search key failed: %s", type(exc).__name__)
        return "failed"
    log.info("Brave's answer to the web search key: %d", status)
    return {200: "ok", 422: "unknown", 401: "refused", 402: "refused", 403: "refused"}.get(status, "failed")


def forget(conn: sqlite3.Connection) -> None:
    """A restore's hold: what the snapshot waited for is over."""
    conn.execute("DELETE FROM alert_state WHERE class IN (?, ?, ?)", (ASKED, TRYING, TELL))


class SearchSetup:
    """`searchers`: the running set, one with the adapter's and the rounds'. `over`: what to say when a person's prompt
    has no room for it. `quiet`: whether nobody talks; asked with True, a message without an answer
    counts too. `tab`: the System tab of the owner's chat, if there is one. `one_chat`: Telegram gives the one bot no
    tabs."""

    def __init__(
        self,
        cfg: Config,
        conn: sqlite3.Connection,
        bot: ServiceBot,
        events: EventLog,
        searchers: set[str],
        *,
        stop: asyncio.Event,
        attempt: Callable[[str], Awaitable[str]],
        delete: Callable[[int, int], Awaitable[None]],
        family: Outbox,
        family_delete: Callable[[int, int], Awaitable[None]],
        over: Callable[[str], str | None],
        running: Callable[[], bool],
        quiet: Callable[[bool], bool],
        upgrading: Callable[[], bool],
        tab: Callable[[], int | None] = lambda: None,
        one_chat: Callable[[], bool] = lambda: False,
        clock: Callable[[], float] = time.time,
        mono: Callable[[], float] = time.monotonic,
    ) -> None:
        self.cfg, self.conn, self.bot, self.events, self.searchers = cfg, conn, bot, events, searchers
        self.stop, self.attempt, self.delete = stop, attempt, delete
        self.family, self.family_delete = family, family_delete
        self.over, self.running, self.quiet, self.upgrading = over, running, quiet, upgrading
        self.tab, self.one_chat = tab, one_chat
        self.clock, self.mono = clock, mono
        self.names = {member.person_id: member.name for member in cfg.members}
        self.owner = next(member.telegram_id for member in cfg.members if member.role == "owner")
        self.started = frozenset(cfg.searchers)  # whom the gateway was started with
        self.started_key = self._key_hash()
        self.wanted: set[str] = set(cfg.searchers)  # whom the config names now, with a key there: the budget's
        self.restart = False  # Core stops to be started again
        self._due_at: float | None = None
        self._pending = 0  # keys that came and are not tried yet
        self._one = asyncio.Lock()
        self._tasks: set[asyncio.Task[None]] = set()  # kept till they end: the loop holds tasks only weakly

    # ---- the card ------------------------------------------------------------------------------------------------
    async def pressed(self, action: str) -> tuple[str, Rows]:
        """`search:card`, `search:connect`, `search:<on or off>:<person>`: what to say, with the card's buttons."""
        what, _, person_id = action.removeprefix(SEARCH_ACTION).partition(":")
        if what == "card":
            return self._card()
        if what == "connect":
            self._mark(ASKED)
            self.events.log("web_search_key_asked")
            return self._say("steps", word=self._word()), []
        if what not in ("on", "off") or person_id not in self.names:
            return self.cfg.locale.service_text("module_unknown"), []
        if what == "on" and not brave_key_stored(self.cfg):
            return self._card()
        try:
            text = self._change(what, person_id)
        except Exception as exc:
            self.events.log("web_search_change_failed", {"error": type(exc).__name__})
            text = self._say("unchanged")
        return self._with_people(text), self._rows()

    def _card(self) -> tuple[str, Rows]:
        text = self._say("card", month=self.cfg.web_search_month)
        self._look()
        return (self._with_people(text, "\n\n") if brave_key_stored(self.cfg) else text), self._rows()

    def _with_people(self, text: str, between: str = "\n") -> str:
        """Each person: on, off, or on after the restart."""
        kinds = {
            one: "has_not" if one not in self.wanted else "has" if one in self.searchers else "soon"
            for one in self.names
        }
        say = self.cfg.locale.service_text
        lines = [say(f"module_own_{kinds[one]}", person=name) for one, name in self.names.items()]
        return text + between + "\n".join(lines)

    def _rows(self) -> Rows:
        if not brave_key_stored(self.cfg):
            return [[(self._say("connect_button"), f"{SEARCH_ACTION}connect")]]
        say, rows = self.cfg.locale.service_text, []
        for one, name in self.names.items():
            does = "off" if one in self.wanted else "on"
            rows.append([(say(f"module_own_{does}_button", person=name), f"{SEARCH_ACTION}{does}:{one}")])
        return [*rows, [(self._say("new_key_button"), f"{SEARCH_ACTION}connect")]]

    def _change(self, does: str, person_id: str) -> str:
        assert self.cfg.source is not None
        name, people = self.names[person_id], list(load_config(self.cfg.source).web_search)
        if does == "on":
            if (over := self.over(person_id)) is not None:
                return over
            set_web_search(self.cfg.source, list(dict.fromkeys([*people, person_id])))
            if person_id in self.started:  # the gateway has it for them
                self.searchers.add(person_id)
        else:
            set_web_search(self.cfg.source, [one for one in people if one != person_id])
            self.searchers.discard(person_id)
        self.events.log(f"web_search_turned_{does}", {"person": person_id})
        self._settle()
        if does == "off":
            return self._say("off", person=name)
        return self._say("on" if person_id in self.searchers else "on_soon", person=name)

    def _look(self) -> None:
        """What the config says now, though the command may have changed it."""
        found = set(self.wanted)
        with contextlib.suppress(Exception):  # a config broken by hand: the next start tells of it
            assert self.cfg.source is not None
            found = set(load_config(self.cfg.source).web_search) if brave_key_stored(self.cfg) else set()
        self.wanted.clear()
        self.wanted.update(found)

    # ---- the key -------------------------------------------------------------------------------------------------
    def _asked(self, sent: float) -> bool:
        """A key was waited for when this was sent: Telegram's times are whole seconds."""
        since = self._marked(ASKED)
        return since is not None and int(since) <= sent <= since + WAIT_SECONDS

    def waits_for(self, message: Mapping[str, Any]) -> str | None:
        """What to answer to a message of the service chat that is no key, while one is waited for."""
        sent = message.get("date")
        return self._say("key_wait", word=self._word()) if self._asked(self._sent(sent)) else None

    def waiting(self) -> list[dict[str, Any]]:
        """For the plugin, which holds a key back while Core is down. Times in whole seconds."""
        since = self._marked(ASKED)
        if since is None or since + WAIT_SECONDS + LATE_SECONDS < self.clock():
            return []
        asked, until = int(since), int(since) + WAIT_SECONDS
        return [
            {"chat": self.owner, "since": asked, "asked": asked, "until": until, "late": until + LATE_SECONDS,
             "pattern": KEY, "form": "key", "thread": self.tab(), "everywhere": self.one_chat()}
        ]  # fmt: skip

    async def message(self, message: Mapping[str, Any]) -> bool:
        """A message of the service part, of whichever bot: True when it was a key or left the wait, and is answered."""
        text = message.get("text", message.get("caption"))
        chat, message_id = as_id((message.get("chat") or {}).get("id")), as_id(message.get("message_id"))
        if not isinstance(text, str) or chat is None or message_id is None:
            return False
        kind = self._kind(text, self._sent(message.get("date")))
        if kind is not None:
            self._taken(kind, text, chat, message_id)
        return kind is not None

    async def claim(self, facts: Mapping[str, Any], *, service: bool) -> bool:
        """A message of the family bot, before anything of it is written: True when nothing else may see it. `service`:
        it stands in the System tab. `typed`: the words as Telegram sent them; `text` has the marks of formatting."""
        chat, message_id, text = as_id(facts.get("chat_id")), as_id(facts.get("message_id")), facts.get("text")
        if chat != self.owner or as_id(facts.get("sender_id")) != self.owner or message_id is None:
            return False
        if not isinstance(text, str):
            return False
        typed, date = facts.get("typed"), facts.get("date")
        text = typed if isinstance(typed, str) else unmarked(text)
        sent = date // 1000 if isinstance(date, int) and not isinstance(date, bool) else self.clock()
        kind = self._kind(text, sent) if service else self._kind_in_own_chat(text, sent)
        if kind is None:
            return False
        # a number of the family bot's: with a service bot of its own `message` notes none, for its numbers are others
        self.conn.execute(
            "INSERT OR IGNORE INTO module_secret_message(chat_id, message_id, at) VALUES (?, ?, ?)",
            (chat, message_id, self.clock()),
        )
        self._taken(kind, text, chat, as_id(facts.get("typed_in")) or message_id)
        return True

    def _kind(self, text: str, sent: float) -> str | None:
        asked, found = self._asked(sent), key_in(text)
        if found is not None:
            return "unasked" if not asked else "key" if found[0] == "alone" else "among"
        return "stop" if asked and self._is_cancel(text) else None

    def _kind_in_own_chat(self, text: str, sent: float) -> str | None:
        """Only a key of Brave's own form is taken here: an account's number may look like any other. Where Telegram
        gives the bot no tabs, this is the service chat too, and a key has no other way."""
        kind, found = self._kind(text, sent), key_in(text)
        if kind == "stop":
            return kind if self.one_chat() else None
        if found is None or not any(one.startswith(BRAVES) for one in _AMONG.findall(spaced(text))):
            return None
        if self.one_chat():
            return kind if kind != "unasked" or found[0] == "alone" else None
        return "own_chat" if found[0] == "alone" else None

    def _is_cancel(self, text: str) -> bool:
        words = {word.casefold() for word in self.cfg.locale.cancel_words}
        return text.strip().strip(".!?\u2026").strip().casefold() in words

    def _taken(self, kind: str, text: str, chat: int, message_id: int) -> None:
        """An error here may hold the key, and so may its text: only its name is logged."""
        self.events.log("web_search_key_message", {"kind": kind})
        try:
            self._take(kind, text, chat, message_id)
        except Exception as exc:
            log.warning("taking a web search key failed: %s", type(exc).__name__)
            self._later(self._answer("key_failed", chat, message_id, own=kind == "own_chat"))

    def _take(self, kind: str, text: str, chat: int, message_id: int) -> None:
        if kind == "stop":
            self._unmark(ASKED)
            self.bot.say(f"search_key:{chat}:{message_id}", self._say(self._left_with()))
        elif kind == "key":
            found = key_in(text)
            assert found is not None
            self._mark(TRYING)
            self._pending += 1
            self._later(self._try(found[1], chat, message_id))
        else:
            self._later(self._answer(f"key_{kind}", chat, message_id, own=kind == "own_chat"))

    def _left_with(self) -> str:
        return "key_kept" if brave_key_stored(self.cfg) else "stopped"

    async def _answer(self, key: str, chat: int, message_id: int, *, own: bool = False) -> None:
        """The message leaves the chat, then what Core says of it: never that it is gone when it is not."""
        deleted = await self._delete(chat, message_id, own)
        text = self._say(key, word=self._word()) if deleted or key == "key_failed" else self._say(f"{key}_left")
        if not deleted:
            text += "\n\n" + self.cfg.locale.text("link_delete_it")
        if own:  # with two bots their messages may have the same number
            self.family.enqueue_text(f"search_key_own:{chat}:{message_id}", chat, text)
        else:
            self.bot.say(f"search_key:{chat}:{message_id}", text)

    async def _delete(self, chat: int, message_id: int, own: bool) -> bool:
        try:
            await (self.family_delete if own else self.delete)(chat, message_id)
        except BadRequest as exc:
            return "not found" in exc.description.lower()  # the owner deleted it
        except Exception as exc:
            log.warning("a key's message could not be deleted: %s", type(exc).__name__)
            return False
        return True

    async def _try(self, key: str, chat: int, message_id: int) -> None:
        """It is held in memory until Brave says yes: a bad new key never takes a good one's place."""
        async with self._one:
            await self._answer("key_taken", chat, message_id)
            try:
                outcome = await self.attempt(key)
            except Exception as exc:
                log.warning("trying the web search key failed: %s", type(exc).__name__)
                outcome = "failed"
            first = not brave_key_stored(self.cfg)
            left = self._marked(ASKED) is None  # they wrote the cancel word meanwhile
            if outcome == "ok" and not left:
                try:
                    ensure_private_dir(self.cfg.keys_dir)
                    write_private(self.cfg.brave_key_path, key.encode())
                except Exception as exc:
                    log.warning("the web search key could not be written: %s", type(exc).__name__)
                    outcome = "failed"
            self._pending -= 1
            if not self._pending:
                self._unmark(TRYING)
            self.events.log("web_search_key_tried", {"outcome": "left" if left else outcome})
            if left:
                return
            name = f"search_key:{chat}:{message_id}:tried"
            if outcome != "ok":
                self._mark(ASKED)
                self.bot.say(name, self._say(f"key_{outcome}", word=self._word()))
                return
            self._unmark(ASKED)
            self._settle()
            text = self._say("key_works" if first or self._due_at is None else "key_new_works")
            self.bot.ask(name, self._with_people(text), self._rows())

    # ---- the restart ---------------------------------------------------------------------------------------------
    def _key_hash(self) -> bytes | None:
        try:
            return hashlib.sha256(self.cfg.brave_key_path.read_bytes()).digest()
        except OSError:
            return None

    def _settle(self) -> None:
        """After a press or a key: whether the gateway must be started anew. Never asked at a start or by a timer, so a
        start asks for none, and a config edited by hand neither."""
        self._look()
        due = bool(self.wanted - self.started) or (bool(self.wanted) and self._key_hash() != self.started_key)
        self._due_at = self.mono() + CALM_SECONDS if due else None
        if due:
            self._mark(TELL)
        else:
            self._unmark(TELL)

    def tick(self) -> None:
        if self._due_at is not None:
            calm = self.mono() >= self._due_at and not self._pending and not self.upgrading()
            waited = self.mono() >= self._due_at + PATIENCE_SECONDS
            if calm and (self.quiet(not waited) or not self.running()):
                self.restart, self._due_at = True, None
                self.stop.set()
        elif not self.restart and self._marked(TELL) is not None and self.running():
            people = ", ".join(name for one, name in self.names.items() if one in self.searchers)
            with transaction(self.conn):
                chat = owner_service_chat(self.conn, self.cfg)
                if people and chat is not None:
                    self.bot.outbox.enqueue_text(
                        f"search_on:{int(self.clock())}", chat, self._say("on_now", people=people)
                    )
                self._unmark(TELL)

    def resume(self) -> None:
        """At Core's start: a key was being tried when the last one stopped, and nobody knows how that went."""
        if self._marked(TRYING) is None:
            return
        with transaction(self.conn):
            self._unmark(TRYING)
            chat = owner_service_chat(self.conn, self.cfg)
            if self._marked(ASKED) is None or chat is None:
                return
            self._mark(ASKED)
            text = self._say("key_failed", word=self._word())
            self.bot.outbox.enqueue_text(f"search_key_again:{int(self.clock())}", chat, text)

    async def run(self, stop: asyncio.Event) -> None:
        self.resume()
        try:
            while not stop.is_set():
                try:
                    self.tick()
                except Exception as exc:  # it is asked again a second later
                    self.events.log("web_search_setup_failed", {"error": type(exc).__name__})
                await sleep_or_stop(stop, TICK_SECONDS)
        finally:
            if self._tasks:  # a key's message is not left in the chat
                await asyncio.wait(set(self._tasks), timeout=DELETE_SECONDS)
            self.drop()

    def drop(self) -> None:
        for task in self._tasks:
            task.cancel()

    async def settle(self) -> None:
        """Until all that goes on in the background is done."""
        while self._tasks:
            await asyncio.wait(set(self._tasks))

    # ---- its parts -----------------------------------------------------------------------------------------------
    def _later(self, work: Awaitable[None]) -> None:
        task = asyncio.create_task(self._guarded(work))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    @staticmethod
    async def _guarded(work: Awaitable[None]) -> None:
        try:
            await work
        except Exception as exc:  # never its text
            log.warning("answering a web search key failed: %s", type(exc).__name__)

    def _marked(self, name: str) -> float | None:
        row = self.conn.execute("SELECT last_sent_at FROM alert_state WHERE class = ?", (name,)).fetchone()
        return None if row is None else float(row["last_sent_at"])

    def _mark(self, name: str) -> None:
        self.conn.execute(
            "INSERT INTO alert_state(class, last_sent_at) VALUES (?, ?) "
            "ON CONFLICT(class) DO UPDATE SET last_sent_at = excluded.last_sent_at",
            (name, self.clock()),
        )

    def _unmark(self, name: str) -> None:
        self.conn.execute("DELETE FROM alert_state WHERE class = ?", (name,))

    def _sent(self, date: object) -> float:
        return float(date) if isinstance(date, int) and not isinstance(date, bool) else self.clock()

    def _word(self) -> str:
        return self.cfg.locale.cancel_words[0]

    def _say(self, key: str, **fields: Any) -> str:
        return self.cfg.locale.service_text(f"web_search_{key}", **fields)
