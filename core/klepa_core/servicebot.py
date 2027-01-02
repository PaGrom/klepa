"""The service bot: the owner's narrow channel for alerts, the status card and buttons
(docs/architecture.md: Service bot)."""

from __future__ import annotations

import asyncio
import hashlib
import secrets
import sqlite3
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from . import __version__, releases, statuscard, upgrade_job
from .aio import sleep_or_stop, until_stopped
from .buttons import button_id, callback_data, used_lately
from .config import Config, ConfigError
from .db import owner_service_chat, transaction
from .events import EventLog, utc_now_iso
from .gatekeeper.outbox import GONE, Outbox
from .health import Check, Health, Probe
from .host.supervisor import GatewayState, Supervisor
from .releases import Release, newer, parse_version
from .statuscard import StatusCard
from .telegram.client import (
    Ambiguous,
    BadRequest,
    BotApi,
    Conflict,
    NotSent,
    TelegramError,
    TooManyRequests,
    Unauthorized,
)
from .upgrade_job import STARTING_KEY, UpgradeRunning

if TYPE_CHECKING:
    from .releasecard import ReleaseCard, Told

BIND_CODE_BYTES = 16  # 128 bits
RELEASE_BUTTON_TTL_SECONDS = 14 * 24 * 3600.0  # a release offer waits two weeks for the owner
MODEL_GONE_SECONDS = 3600.0  # the offer of the account's models, at most once an hour
_MODEL_ACTION = "model:"
_UPGRADE_ACTION = "upgrade:"
_LATER_ACTION = "upgrade_later:"
_OFFER = "release_offer:"  # in alert_state, with the version: its card was sent
OWN_ACTION = "own:"  # what is a part of Klepa (#1112): own:<entry> shows its card, own:<entry>:<on|off>:<person>
SEARCH_ACTION = "search:"  # web search (#1238): its card, connect, and <on|off>:<person>
MODULE_ACTION = "module:"  # a module's card (#635): module:<request>:<hash of what it showed>:<choice>
MODULE_PAGE = "page:"  # after MODULES_ACTION: a page of a module's log, shown in the message that was pressed
MODULE_DETAILS = "more"  # the one choice that decides nothing: its button stays, also after another was pressed
MODULES_ACTION = "modules:"  # the list (#1144); with an id that module's details, with +<id> its install card
Rows = list[list[tuple[str, str]]]  # of buttons: label, action
CHECK_ACTION = "check_updates"  # the owner's own look for a newer release (#1293)
ASKED_LOOK_SECONDS = 20.0  # an asked look waits no longer for GitHub: somebody waits for the answer
SAME_ASK_SECONDS = 10.0  # a press so soon after an answer is the same question
_LABEL_CHARS = 64
STARTING_HELD_SECONDS = 60.0  # the "upgrading" line waits for the job to start, launchctl's own tries included
DEAD_EVERY = 24 * 3600.0  # a dead service bot is told by the family bot, once a day per reason (#228)
CONFLICTS_TOLD = 4  # in a row, a minute apart: one right after a dropped poll is Core's own, still held by Telegram


def tell_dead(cfg: Config, family: Outbox, events: EventLog, why: str, now: float) -> bool:
    """The service bot cannot report itself, so the family bot tells the owner, in their own chat (#228). `why` is
    refused (its token), taken (another program polls it), unread (its token file) or same (the family bot's token in
    it). True when it was queued."""
    name = f"service_bot_dead:{why}"
    row = family.conn.execute("SELECT last_sent_at FROM alert_state WHERE class=?", (name,)).fetchone()
    if row is not None and 0 <= now - float(row["last_sent_at"]) < DEAD_EVERY:
        return False
    owner = next(member for member in cfg.members if member.role == "owner")
    text = cfg.locale.service_text(f"service_bot_{why}", path=cfg.service_token_file)
    with transaction(family.conn):
        family.enqueue_text(f"{name}:{int(now)}", owner.telegram_id, text)
        _mark(family.conn, name, now)
    events.log("alert_queued", {"alert": name})
    return True


def tell_unbound(cfg: Config, conn: sqlite3.Connection, family: Outbox, events: EventLog, now: float) -> bool:
    """The service bot has no chat with the config's owner, a new one maybe, so nothing it says reaches them: the
    family bot tells them, once until it is bound (#903). True when it was queued."""
    name = "service_bot_unbound"
    if owner_service_chat(conn, cfg) is not None:
        conn.execute("DELETE FROM alert_state WHERE class = ?", (name,))
        return False
    if conn.execute("SELECT 1 FROM alert_state WHERE class = ?", (name,)).fetchone() is not None:
        return False
    owner = next(member for member in cfg.members if member.role == "owner")
    with transaction(conn):
        family.enqueue_text(f"{name}:{int(now)}", owner.telegram_id, cfg.locale.service_text(name))
        _mark(conn, name, now)
    events.log("alert_queued", {"alert": name})
    return True


def _mark(conn: sqlite3.Connection, name: str, now: float) -> None:
    conn.execute(
        "INSERT INTO alert_state(class, last_sent_at) VALUES (?, ?) "
        "ON CONFLICT(class) DO UPDATE SET last_sent_at=excluded.last_sent_at",
        (name, now),
    )


def new_bind_code() -> str:
    return secrets.token_urlsafe(BIND_CODE_BYTES)


async def bind_owner_chat(
    cfg: Config,
    api: BotApi,
    conn: sqlite3.Connection,
    code: str,
    confirm: Callable[[str], bool],
    *,
    deadline_seconds: float = 600.0,
    poll_timeout: int = 30,
) -> int | None:
    """Wait for '/start <code>' from the owner's own account in a private chat, confirm in the terminal and store
    the chat. The code alone is not enough: it must come from the configured owner."""
    owner = next(member for member in cfg.members if member.role == "owner")
    expected = f"/start {code}"
    offset: int | None = None
    deadline = time.monotonic() + deadline_seconds
    while time.monotonic() < deadline:
        for update in await api.get_updates(offset, poll_timeout):
            offset = int(update["update_id"]) + 1
            msg = update.get("message") or {}
            chat = msg.get("chat") or {}
            sender = msg.get("from") or {}
            if (msg.get("text") or "").strip() != expected:
                continue
            from_owner = sender.get("id") == owner.telegram_id and chat.get("id") == owner.telegram_id
            if chat.get("type") != "private" or not from_owner:
                continue
            name = sender.get("first_name", "?")
            question = f"Bind the service bot to the chat of {name} (Telegram id {sender['id']})? [y/N] "
            if not confirm(question):
                return None
            with transaction(conn):
                conn.execute(
                    "INSERT INTO service_binding(person_id, chat_id, bound_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(person_id) DO UPDATE SET chat_id=excluded.chat_id, bound_at=excluded.bound_at",
                    (owner.person_id, int(chat["id"]), utc_now_iso()),
                )
            await api.get_updates(offset, 0)  # acknowledge, so Core never sees the code
            return int(chat["id"])
    return None


BUTTON_TTL_SECONDS = 7 * 24 * 3600
CARD_CHECK_SECONDS = 15.0  # how soon the status card is pinned after its send, or sent again when it is gone
CARD_AGAIN_SECONDS = 600.0  # an edit of the card nobody answered is made again after so long
ATTENTION = "attention"  # alert_state class: when the list was last told (#398)
ATTENTION_ITEM = "attention_item"  # alert_state class prefix: each item last told, by its digest (#401)
ATTENTION_EVERY = 24 * 3600  # the list again a day later, like the old Klepa's; at once only for a new item
SET_ASIDE_ACTION = "attention_set_aside:"  # the button under the list: the unread originals it showed leave it
ATTENTION_CHECK_SECONDS = 600
ATTENTION_ITEMS = 20  # a long list is cut: the rest are counted
REJECTED_LOG_SECONDS = 3600.0
_REJECTED_SENDERS_KEPT = 1000


class ServiceBot:
    def __init__(
        self,
        cfg: Config,
        api: BotApi,
        conn: sqlite3.Connection,
        outbox: Outbox,
        health: Health,
        events: EventLog,
        *,
        probe: Callable[[], Awaitable[Probe]],
        clock: Callable[[], float] = time.time,
        supervisor: Supervisor | None = None,
    ) -> None:
        self.cfg = cfg
        self.api = api
        self.conn = conn
        self.outbox = outbox
        self.health = health
        self.events = events
        self.probe = probe
        self.clock = clock
        self.supervisor = supervisor  # the Pause and Resume buttons, when a host is set up
        # one-bot v3 channel mode: OpenClaw answers every callback before Core sees the press, and Telegram takes one
        # answer (#319): Core's word goes in the System tab instead
        self.channel = False
        self.family: Outbox | None = None  # with a bot of its own: the family bot's outbox, which tells of a dead one
        self.on_restore_done: Callable[[], None] | None = None  # set in the HOLD of restore (stage 4c part 4B)
        # A model the account no longer has: its models as buttons, and the owner's press picks the next one
        # (2026-12-08). Klepa never picks a model itself.
        self.models: Callable[[], list[tuple[str, str]]] | None = None
        self.on_model_chosen: Callable[[str], None] | None = None
        # A newer release (the installer design, section 6): offered once, and the owner's press starts the upgrade.
        self.on_upgrade: Callable[[str], None] | None = None
        self.latest: Callable[[], Release | None] = releases.latest  # what the owner's own look asks (#1293)
        self.card: ReleaseCard | None = None  # what a new version brings, for its offer (#1267)
        self.asking: asyncio.Task[None] | None = None  # that look, while it is under way
        self.mono: Callable[[], float] = time.monotonic  # for these two: a clock set back opens no gap
        self._asked_at = float("-inf")  # when the last one was answered
        self._started_at = float("-inf")  # when an upgrade was started: its job needs seconds to take its lock
        # A module's card (#635): the desk takes the press and gives back what to tell the owner.
        self.on_module: Callable[[str], Awaitable[tuple[str, Rows]]] | None = None
        # The list of the modules, with a button for each one's details (#1144).
        self.on_modules: Callable[[str], Awaitable[tuple[str, Rows]]] | None = None
        # What is a part of Klepa and given to one person at a time (#1112): the same, with the buttons to put under it.
        # Set only where there is something to give.
        self.on_own: Callable[[str], Awaitable[tuple[str, Rows]]] | None = None
        # Web search (#1238): its card, and the owner's messages, of which one may be the key it waits for.
        self.on_search: Callable[[str], Awaitable[tuple[str, Rows]]] | None = None
        self.on_text: Callable[[dict[str, Any]], Awaitable[bool]] | None = None
        self.waits_for: Callable[[dict[str, Any]], str | None] | None = None
        self.version = __version__
        self.owner = next(member for member in cfg.members if member.role == "owner")
        self._rejected_at: dict[int | None, float] = {}
        self._edited_at = 0.0  # when `tend_card` last wrote the card

    def _is_owner(self, chat: dict[str, Any], sender: dict[str, Any]) -> bool:
        bound = owner_service_chat(self.conn, self.cfg)
        return (
            bound is not None
            and chat.get("type") == "private"
            and chat.get("id") == bound
            and sender.get("id") == self.owner.telegram_id
        )

    def _rejected(self, sender: dict[str, Any]) -> None:
        """Log a rejected update at most once an hour per sender, so strangers cannot flood the event log."""
        from_id = sender.get("id") if isinstance(sender.get("id"), int) else None
        now = self.clock()
        if now - self._rejected_at.get(from_id, float("-inf")) < REJECTED_LOG_SECONDS:
            return
        if len(self._rejected_at) >= _REJECTED_SENDERS_KEPT:
            self._rejected_at.clear()
        self._rejected_at[from_id] = now
        self.events.log("service_update_rejected", {"from_id": from_id})

    def _actions(self) -> list[str]:
        """Status, and with a host set up Pause, or Resume while the host is paused or Core stopped it: a stopped
        host stays down until Resume."""
        if self.on_restore_done is not None:
            return ["status", "restore_done"]
        if self.supervisor is None:
            return ["status"]
        return ["status", "resume" if self._held() else "pause"]

    def _held(self) -> bool:
        """Whether Resume has something to do."""
        host = self.supervisor
        return host is not None and (host.paused or host.gave_up or host.state is GatewayState.STOPPED)

    def queued(self, key: str) -> bool:
        """A send of this key is in the outbox already, in whatever state."""
        return self.conn.execute("SELECT 1 FROM outbound WHERE idempotency_key = ?", (key,)).fetchone() is not None

    async def _look(self) -> Check:
        env = await asyncio.to_thread(self.health.environment)  # pmset may take its whole timeout
        probe = await self.probe()
        if not probe.ok:  # the owner reads it in words, without the code (#865)
            self.events.log("documents_unavailable", {"error": probe.label})
        return self.health.check(probe, env)

    async def send_status(self, key: str) -> bool:
        """Answer the owner with how things are, under fresh one-time buttons; the card says the same from now on.
        With no card yet, the answer becomes it. Idempotent by key."""
        chat_id = owner_service_chat(self.conn, self.cfg)
        if chat_id is None or self.queued(key):
            return False
        text = (await self._look()).card
        if self._keeps_card():
            return self._put_card(chat_id, text, answer=key)
        return self._send_with_buttons(key, chat_id, text)

    # ---- the status card (#858) ----------------------------------------------------------------------------------
    def _keeps_card(self) -> bool:
        """Not without the daily check that keeps it true, nor in the HOLD of restore, which has a report instead."""
        return self.cfg.daily_line_at is not None and self.on_restore_done is None

    def _card(self, chat_id: int) -> StatusCard | None:
        return statuscard.load(self.conn, self.api.bot_id, chat_id)

    def has_card(self) -> bool:
        chat_id = owner_service_chat(self.conn, self.cfg)
        return chat_id is not None and self._keeps_card() and self._card(chat_id) is not None

    def _starting(self) -> bool:
        return self.supervisor is not None and self.supervisor.state is GatewayState.STARTING

    def _is_card(self, chat_id: int, message_id: object) -> bool:
        """The message is the card, though its loop may not have looked since it arrived."""
        card = self._card(chat_id) if self._keeps_card() else None
        if card is None or card.key is None or message_id is None:
            return False
        return message_id == (card.message_id or self.outbox.message_id(card.key))

    def _put_card(self, chat_id: int, text: str, *, new: bool = False, answer: str | None = None) -> bool:
        """The card says `text`: by an edit, which notifies nobody, or as a new silent message when there is none, or
        one is wanted (`new`). `answer`: the owner asked, and the message of this key answers them: it is the new card,
        or an ordinary message beside the edited one. The state is read and written in the one transaction."""
        fresh = statuscard.KEY + secrets.token_hex(8)
        with transaction(self.conn):
            if answer is not None and self.queued(answer):
                return False  # the same press or message once more
            card = self._card(chat_id)
            if card is not None:
                self._arrived(card)
            gone = card is not None and card.key is not None and self.outbox.error(card.key) == GONE
            if card is not None and gone and answer is None and self._answer_is_card(card):
                gone = False
            here = card is not None and (card.tab == self.outbox.tab(chat_id) or not self.outbox.tabs_known())
            if card is not None and card.message_id is not None and here and not gone and not new:
                self.outbox.withdraw_edits(chat_id, card.message_id)
                card.key = fresh
                queued = self._queue_with_buttons(fresh, chat_id, text, edit=card.message_id, marked=card.tab is None)
                self._pin(card)
                card.answer = answer
                if answer is not None:
                    queued = self._queue_with_buttons(answer, chat_id, text)
            else:
                old, asked = None, answer is not None
                if card is not None:
                    if card.key is not None and card.message_id is None:
                        if self.outbox.state(card.key) == "SENDING":
                            # it is on its way this very moment
                            return answer is not None and self._queue_with_buttons(answer, chat_id, text)
                        if self.outbox.withdraw(card.key) and not card.key.startswith(statuscard.KEY):
                            asked = True  # an answer that had not left yet: this one is it now
                    old = card.old if gone or card.message_id is None else card.message_id
                card = StatusCard(self.api.bot_id, chat_id, answer or fresh, old=old)
                queued = self._queue_with_buttons(answer or fresh, chat_id, text, silent=not asked)
            if queued:
                card.starting, card.slow = self._starting(), self.health.telegram_slow()
                statuscard.save(self.conn, card)
        return queued

    def _arrived(self, card: StatusCard) -> bool:
        """The card's send is confirmed: it is known by its message now, pinned, and the one before it unpinned."""
        if card.message_id is not None or card.key is None or self.outbox.state(card.key) != "CONFIRMED":
            return False
        card.message_id = self.outbox.message_id(card.key)
        card.tab = self.outbox.tab(card.chat_id)
        self._pin(card)
        if card.old is not None:
            unpin = f"{statuscard.KEY}unpin:{secrets.token_hex(8)}"
            self.outbox.enqueue_pin(unpin, card.chat_id, card.old, pinned=False)
            card.old = None
        return True

    def _answer_is_card(self, card: StatusCard) -> bool:
        """The owner deleted the card and asked for the status: the answer went out with the edit that found the card
        gone, and it becomes the card (#865). Not one Telegram refused, or may not have heard."""
        if card.answer is None or self.outbox.state(card.answer) in (None, "FAILED", "UNKNOWN"):
            return False
        card.key, card.answer = card.answer, None
        card.message_id = card.tab = card.pin = card.old = None
        self._arrived(card)
        return True

    def _pin(self, card: StatusCard) -> None:
        """Once; again only when Telegram refused it or may not have heard it."""
        if card.message_id is None:
            return
        if card.pin is None or self.outbox.state(card.pin) in (None, "FAILED", "UNKNOWN"):
            card.pin = f"{statuscard.KEY}pin:{secrets.token_hex(8)}"
            self.outbox.enqueue_pin(card.pin, card.chat_id, card.message_id)

    async def tend_card(self) -> None:
        """What came of the card's last send or edit. A card that is gone, or was a snapshot's, comes anew, unless an
        answer that has just gone out can be it. It is edited when a start it was made in is over, when Telegram became
        slow or is so no longer, and when nobody knows what became of its last edit."""
        chat_id = owner_service_chat(self.conn, self.cfg)
        if chat_id is None or not self._keeps_card():
            return
        card = self._card(chat_id)
        if card is None:
            return
        if card.key is None:  # after a restore: not while a start is under way, or the card would say so all day
            if self._starting():
                return
        elif card.message_id is None:
            with transaction(self.conn):
                if self._arrived(card):
                    statuscard.save(self.conn, card)
            return
        else:
            self.outbox.withdraw_edits(chat_id, card.message_id, keep=card.key)
            if self.outbox.error(card.key) == GONE:
                with transaction(self.conn):
                    if self._answer_is_card(card):
                        statuscard.save(self.conn, card)
                        return
            elif self._starting() or not (
                card.starting
                or self._lacks_button(card.key)
                or card.slow != self.health.telegram_slow()
                or (self.outbox.state(card.key) == "UNKNOWN" and self.clock() - self._edited_at >= CARD_AGAIN_SECONDS)
            ):
                return
        self._edited_at = self.clock()
        text = (await self._look()).card
        if self._card(chat_id) == card:  # nobody put another one meanwhile
            self._put_card(chat_id, text)

    def _standing_buttons(self) -> list[tuple[str, str]]:
        """Under the status at any time, each in a row of its own: the modules, with the links among them (#1112,
        #1144), and the look for a newer release (#1293)."""
        if self.on_restore_done is not None:
            return []
        say, standing = self.cfg.locale.service_text, []
        if self.on_modules is not None:
            standing.append((say("module_list_button"), MODULES_ACTION))
        elif self.on_own is not None:
            standing.append((say("module_links_button"), f"{OWN_ACTION}links"))
        if self.on_upgrade is not None:
            standing.append((say("check_updates_button"), CHECK_ACTION))
        return standing

    def _lacks_button(self, key: str) -> bool:
        """The card was written by a Klepa that had no such button yet, or another one."""
        rows = self.conn.execute("SELECT action FROM button_action WHERE outbound_key = ?", (key,))
        has = {str(row["action"]) for row in rows}
        return any(action not in has for _, action in self._standing_buttons())

    async def card_forever(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            await until_stopped(stop, self.tend_card())
            await sleep_or_stop(stop, CARD_CHECK_SECONDS)

    def _send_with_buttons(
        self,
        key: str,
        chat_id: int,
        text: str,
        reply_to: int | None = None,
        *,
        rows: list[list[tuple[str, str]]] | None = None,
        alert: str | None = None,
        ttl: float = BUTTON_TTL_SECONDS,
        also: Callable[[], None] | None = None,
    ) -> bool:
        """`rows` of (label, action); by default one row of the status actions. With `alert`, its class is marked sent
        in the same transaction, and `also` runs in it."""
        with transaction(self.conn):
            queued = self._queue_with_buttons(key, chat_id, text, reply_to, rows=rows, ttl=ttl)
            if queued and alert is not None:
                self._mark_alert(alert)
            if queued and also is not None:
                also()
        return queued

    def _queue_with_buttons(
        self,
        key: str,
        chat_id: int,
        text: str,
        reply_to: int | None = None,
        *,
        rows: list[list[tuple[str, str]]] | None = None,
        ttl: float = BUTTON_TTL_SECONDS,
        edit: int | None = None,
        marked: bool = False,
        silent: bool = False,
    ) -> bool:
        """In the caller's transaction: a new message, or the text and buttons of the message `edit`, which is `marked`
        when it stands outside the service part's tab."""
        if rows is None:
            say = self.cfg.locale.service_text
            rows = [[(say(f"{action}_button"), action) for action in self._actions()]]
            rows += [[standing] for standing in self._standing_buttons()]
        buttons = [[(secrets.token_hex(16), label, action) for label, action in row] for row in rows]  # 128 bits each
        keyboard = [
            [{"text": label, "callback_data": callback_data(action_id)} for action_id, label, _ in row]
            for row in buttons
        ]
        markup = {"inline_keyboard": keyboard}
        if edit is None:
            queued = self.outbox.enqueue_text(key, chat_id, text, reply_to, reply_markup=markup, silent=silent)
        else:
            queued = self.outbox.enqueue_edit(key, chat_id, edit, text, markup, marked=marked)
            # known before Telegram answers: its buttons are this message's even when the answer never comes
            self.conn.execute("UPDATE outbound SET telegram_message_id=? WHERE idempotency_key=?", (edit, key))
        if not queued:
            return False
        for row in buttons:
            for action_id, _, action in row:
                self.conn.execute(
                    "INSERT INTO button_action(id, action, chat_id, outbound_key, expires_at) VALUES (?, ?, ?, ?, ?)",
                    (action_id, action, chat_id, key, self.clock() + ttl),
                )
        return True

    def queue_with_resume(self, key: str, chat_id: int, text: str) -> bool:
        """An alert that asks for Resume, with that button under it. In the caller's transaction."""
        row = [(self.cfg.locale.service_text("resume_button"), "resume")]
        return self._queue_with_buttons(key, chat_id, text, rows=[row])

    def say(self, key: str, text: str) -> bool:
        """One message to the owner, once per key; False with no chat to send it to."""
        chat_id = owner_service_chat(self.conn, self.cfg)
        return chat_id is not None and self.outbox.enqueue_text(key, chat_id, text)

    def ask(self, key: str, text: str, rows: list[list[tuple[str, str]]]) -> bool:
        """The same with buttons: rows of (label, action)."""
        chat_id = owner_service_chat(self.conn, self.cfg)
        return chat_id is not None and self._send_with_buttons(key, chat_id, text, rows=rows)

    def replace(self, key: str, chat_id: int, message_id: int, text: str, rows: Rows) -> bool:
        """A message of this bot's says something else from now on, under other buttons (#1226). An edit of it that has
        not left yet never lands over this one."""
        with transaction(self.conn):
            if self.queued(key):
                return False
            self.outbox.withdraw_edits(chat_id, message_id)
            marked = self.outbox.tab(chat_id) is None
            return self._queue_with_buttons(key, chat_id, text, rows=rows, edit=message_id, marked=marked)

    async def _answer_press(
        self,
        key: str,
        chat_id: int,
        answers: Callable[[str], Awaitable[tuple[str, Rows]]] | None,
        action: str,
        nobody: str,
        edit: int | None = None,
    ) -> None:
        text, rows = await answers(action) if answers is not None else (self.cfg.locale.service_text(nobody), [])
        if edit is not None and rows:
            self.replace(key, chat_id, edit, text, rows)
        elif rows:
            self._send_with_buttons(key, chat_id, text, rows=rows)
        elif text:  # else the answer is a card that was sent already
            self.outbox.enqueue_text(key, chat_id, text)

    def _mark_alert(self, name: str) -> None:
        _mark(self.conn, name, self.clock())

    async def offer_models(self, current: str) -> bool:
        """The account no longer has `current`: the models it offers now, one button each, at most once an hour. True
        when the offer was queued."""
        chat_id = owner_service_chat(self.conn, self.cfg)
        if chat_id is None:
            return False
        row = self.conn.execute("SELECT last_sent_at FROM alert_state WHERE class='host_model_gone'").fetchone()
        if row is not None and self.clock() - float(row["last_sent_at"]) < MODEL_GONE_SECONDS:
            return False
        offered = await asyncio.to_thread(self.models) if self.models is not None else []
        key = f"alert:host_model_gone:{secrets.token_hex(8)}"
        self.events.log("alert_queued", {"alert": "host_model_gone", "offered": len(offered)})
        if not offered:
            text = self.cfg.locale.service_text("model_gone_unlisted", model=current)
            with transaction(self.conn):
                self._mark_alert("host_model_gone")
                return self.outbox.enqueue_text(key, chat_id, text)
        rows = [[(name[:_LABEL_CHARS], _MODEL_ACTION + model)] for model, name in offered]
        text = self.cfg.locale.service_text("model_gone", model=current)
        return self._send_with_buttons(key, chat_id, text, rows=rows, alert="host_model_gone")

    def _pick_model(self, action_id: str, outbound_key: str, chat_id: int, model: str) -> None:
        """One pick per offer: the offer's other buttons are spent with it."""
        self.conn.execute(
            "UPDATE button_action SET used_at=? WHERE outbound_key=? AND used_at IS NULL", (utc_now_iso(), outbound_key)
        )
        self.events.log("model_picked", {"model": model})
        try:
            if self.on_model_chosen is None:
                raise ConfigError("nothing takes the pick")
            self.on_model_chosen(model)
        except (ConfigError, OSError) as exc:
            self.events.log("model_pick_failed", {"error": type(exc).__name__})
            self.outbox.enqueue_text(
                f"model_kept:{action_id}", chat_id, self.cfg.locale.service_text("model_switch_failed", model=model)
            )
            return
        self.outbox.enqueue_text(
            f"model_switching:{action_id}", chat_id, self.cfg.locale.service_text("model_switching", model=model)
        )

    def offered(self, version: str) -> bool:
        return self.conn.execute("SELECT 1 FROM alert_state WHERE class=?", (_OFFER + version,)).fetchone() is not None

    def offer_release(self, release: Release, asked: str | None = None, told: Told | None = None) -> bool:
        """A release newer than this Core, offered once per version with «upgrade» and «not now». `asked`: the key of
        the answer to the owner who asked, offered as often as they ask; the daily look then leaves that version out.
        `told`: the card with what is new in it (#1267). True when queued."""
        if not newer(release.version, self.version):
            return False
        offered = _OFFER + release.version
        if asked is None and self.offered(release.version):
            return False
        chat_id = owner_service_chat(self.conn, self.cfg)
        if chat_id is None:
            return False
        locale = self.cfg.locale
        text = None if told is None else told.text
        if text is None:
            text = locale.service_text("release_offer", version=release.version, url=release.url)
        news = None if self.card is None or told is None or not told.news else self.card.news
        row = [
            (locale.service_text("upgrade_button"), _UPGRADE_ACTION + release.version),
            (locale.service_text("upgrade_later_button"), _LATER_ACTION + release.version),
        ]
        queued = self._send_with_buttons(
            asked or offered,
            chat_id,
            text,
            rows=[row],
            alert=offered,
            ttl=RELEASE_BUTTON_TTL_SECONDS,
            also=None if news is None else lambda: news.offered(release.version),
        )
        if queued:
            self.events.log("release_offered", {"version": release.version, "asked": asked is not None})
        return queued

    def offer_waits(self) -> str | None:
        """The newest version whose offer still has its buttons, when it is newer than this Core (#1267)."""
        rows = self.conn.execute(
            "SELECT action FROM button_action WHERE used_at IS NULL AND expires_at > ? AND action LIKE ?",
            (self.clock(), _UPGRADE_ACTION + "%"),
        )
        offered = [str(row["action"]).removeprefix(_UPGRADE_ACTION) for row in rows]
        return max((one for one in offered if newer(one, self.version)), key=parse_version, default=None)

    async def check_releases(self, day: str, *, latest: Callable[[], Release | None] = releases.latest) -> None:
        """The daily look at GitHub's latest release; a failure waits for the next day."""
        try:
            release = await asyncio.to_thread(latest)
        except Exception as exc:  # the network, GitHub, its answer: none of it may stop the scheduler
            self.events.log("release_check_failed", {"error": type(exc).__name__})
            return
        if release is None or not newer(release.version, self.version) or self.offered(release.version):
            return
        if self.card is None:
            self.offer_release(release)
        else:  # its loop sends the offer, with what is new: the jobs after this one do not wait for the words
            self.card.take(release)

    def _ask_for_updates(self, key: str, chat_id: int) -> None:
        """The owner's press (#1293): a look at GitHub now, beside the other presses, which do not wait for it. A press
        while it is under way, or right after its answer, is the same question."""
        under_way = self.asking is not None and not self.asking.done()
        if under_way or self.mono() - self._asked_at < SAME_ASK_SECONDS or self.queued(key):
            return
        self.asking = asyncio.create_task(self._tell_updates(key, chat_id))

    async def _tell_updates(self, key: str, chat_id: int) -> None:
        say = self.cfg.locale.service_text
        try:
            text = say("upgrade_running")
            if not self.upgrading():
                try:
                    release = await asyncio.wait_for(asyncio.to_thread(self.latest), ASKED_LOOK_SECONDS)
                except Exception as exc:  # the network, GitHub, its answer
                    self.events.log("release_check_failed", {"error": type(exc).__name__, "asked": True})
                    daily = self.cfg.release_check_at is not None
                    text = say("updates_unknown" if daily else "updates_unknown_no_daily")
                else:
                    if not self.upgrading():  # the owner may have pressed an older offer meanwhile
                        if release is None or not newer(release.version, self.version):
                            text = say("updates_none", version=self.version)
                        else:
                            told = None if self.card is None else await self._told(self.card, release, key, chat_id)
                            if not self.upgrading():
                                if self.offer_release(release, asked=key, told=told) and self.card is not None:
                                    self.card.sent()
                                return
            self.outbox.enqueue_text(key, chat_id, text)
        except Exception as exc:
            self.events.log("updates_not_told", {"error": type(exc).__name__})
        finally:
            if self.card is not None:
                self.card.answered()
            self._asked_at = self.mono()

    async def _told(self, card: ReleaseCard, release: Release, key: str, chat_id: int) -> Told:
        """What the version brings; when that takes longer, they hear at once that she is looking (#1267)."""
        looking = self.cfg.locale.service_text("release_looking", version=release.version)
        return await card.asked(release, lambda: self.outbox.enqueue_text(f"{key}:looking", chat_id, looking))

    def _just_started(self) -> bool:
        """An upgrade was started a moment ago: its job may not hold the lock yet, and a second start would end it."""
        return self.mono() - self._started_at < STARTING_HELD_SECONDS

    def upgrading(self) -> bool:
        return self._just_started() or upgrade_job.running(self.cfg)

    async def _answer_release(self, action: str, action_id: str, outbound_key: str, chat_id: int) -> None:
        """One answer per offer: its other button is spent with it, and an upgrade spends every offer, so no second
        press starts a second job."""
        self.conn.execute(
            "UPDATE button_action SET used_at=? WHERE outbound_key=? AND used_at IS NULL", (utc_now_iso(), outbound_key)
        )
        if action.startswith(_UPGRADE_ACTION):
            offers = [
                str(row[0])
                for row in self.conn.execute(
                    "SELECT DISTINCT outbound_key FROM button_action WHERE used_at IS NULL AND (action LIKE ? OR "
                    "action LIKE ?)",
                    (_UPGRADE_ACTION + "%", _LATER_ACTION + "%"),
                )
            ]
            self.conn.execute(
                "UPDATE button_action SET used_at=? WHERE used_at IS NULL AND (action LIKE ? OR action LIKE ?)",
                (utc_now_iso(), _UPGRADE_ACTION + "%", _LATER_ACTION + "%"),
            )
            for offer in offers:  # the older offers grey too, none ticked (the review of #183, M3)
                self.outbox.retire_buttons(offer, chat_id)
        locale = self.cfg.locale
        if action.startswith(_LATER_ACTION):
            self.events.log("release_later", {"version": action.removeprefix(_LATER_ACTION)})
            self.outbox.enqueue_text(f"upgrade_later:{action_id}", chat_id, locale.service_text("upgrade_later"))
            return
        version = action.removeprefix(_UPGRADE_ACTION)
        if not newer(version, self.version):
            text = locale.service_text("upgrade_current", version=self.version)
            self.outbox.enqueue_text(f"upgrade_current:{action_id}", chat_id, text)
            return
        if self._just_started():  # by an offer that was spent, before this one was made
            self.outbox.enqueue_text(f"upgrade_running:{action_id}", chat_id, locale.service_text("upgrade_running"))
            return
        if self.card is not None:
            self.card.news.pressed(version)
        # in the database before the job can stop Core, which withdraws it unsent; held until the job has started (#189)
        starting = f"{STARTING_KEY}{action_id}"
        text = locale.service_text("upgrade_starting", version=version)
        self.outbox.enqueue_text(starting, chat_id, text, not_before=self.clock() + STARTING_HELD_SECONDS)
        try:
            if self.on_upgrade is None:
                raise ConfigError("nothing starts the upgrade")
            self._started_at = self.mono()
            await asyncio.to_thread(self.on_upgrade, version)  # launchctl may take seconds
        except UpgradeRunning:
            self._started_at = float("-inf")  # its lock says it from now on
            self.outbox.withdraw(starting)
            self.outbox.enqueue_text(f"upgrade_running:{action_id}", chat_id, locale.service_text("upgrade_running"))
            return
        except Exception as exc:  # the press is answered whatever went wrong
            self._started_at = float("-inf")
            self.outbox.withdraw(starting)
            self.events.log("upgrade_not_started", {"error": type(exc).__name__})
            text = locale.service_text("upgrade_not_started", version=version)
            self.outbox.enqueue_text(f"upgrade_not_started:{action_id}", chat_id, text)
            return
        self.events.log("upgrade_started", {"version": version})
        self.outbox.release(starting)

    def send_restore_report(self, key: str, text: str) -> bool:
        """The report of a restore, with the button that leaves its HOLD. Idempotent by key."""
        chat_id = owner_service_chat(self.conn, self.cfg)
        if chat_id is None:
            return False
        return self._send_with_buttons(key, chat_id, text)

    def send_attention(self) -> bool:
        """The owner's "needs attention" list (#398): at once when it has an item not told before, else a day after it
        was last told; an item leaving it tells nothing new (#401). Unread originals come with a button that sets them
        aside, off the list and its count, when they can never be read."""
        items = self.health.attention()
        if not items:
            self.conn.execute("DELETE FROM alert_state WHERE class = ? OR class LIKE ?", (ATTENTION, f"{ATTENTION}%:%"))
            return False
        chat_id = owner_service_chat(self.conn, self.cfg)
        if chat_id is None:
            return False
        keys = {hashlib.sha256(item.encode()).hexdigest()[:16] for item in items}
        told = {
            str(row[0]).removeprefix(f"{ATTENTION_ITEM}:")
            for row in self.conn.execute("SELECT class FROM alert_state WHERE class LIKE ?", (f"{ATTENTION_ITEM}:%",))
        }
        row = self.conn.execute("SELECT last_sent_at FROM alert_state WHERE class = ?", (ATTENTION,)).fetchone()
        lately = row is not None and 0 <= self.clock() - float(row["last_sent_at"]) < ATTENTION_EVERY
        if lately and keys <= told:
            return False
        loc = self.cfg.locale
        lines = [loc.service_text("attention_head"), *(f"• {item}" for item in items[:ATTENTION_ITEMS])]
        if len(items) > ATTENTION_ITEMS:
            lines.append(loc.service_text("attention_more", count=len(items) - ATTENTION_ITEMS))
        unread = self.health.unread_ids()
        shown = unread[: max(0, ATTENTION_ITEMS - (len(items) - len(unread)))]  # sends come first in the list
        if shown:
            lines.append(loc.service_text("attention_unread_hint"))
        lines.append(loc.service_text("attention_repeat"))
        digest = hashlib.sha256(chr(10).join(items).encode()).hexdigest()[:16]
        key = f"{ATTENTION}:{digest}:{int(self.clock())}"
        if shown:
            rows = [[(loc.service_text("attention_set_aside_button"), SET_ASIDE_ACTION + ",".join(shown))]]
            sent = self._send_with_buttons(key, chat_id, "\n".join(lines), rows=rows, alert=ATTENTION)
        else:
            with transaction(self.conn):
                sent = self.outbox.enqueue_text(key, chat_id, "\n".join(lines))
                if sent:
                    self._mark_alert(ATTENTION)
        if not sent:
            return False
        with transaction(self.conn):
            self.conn.execute("DELETE FROM alert_state WHERE class LIKE ?", (f"{ATTENTION_ITEM}:%",))
            for item in keys:
                self._mark_alert(f"{ATTENTION_ITEM}:{item}")
        return True

    def _set_aside(self, action: str, action_id: str, chat_id: int) -> None:
        """The owner's "these can never be read": the unread originals the list showed leave it and the count (#401).
        One that fails later, or is sent again and fails again, is listed again."""
        ids = [part for part in action.removeprefix(SET_ASIDE_ACTION).split(",") if part]
        if not ids:
            return
        cursor = self.conn.execute(
            "UPDATE evidence SET unread_set_aside_at = ? WHERE state = 'failed' AND unread_set_aside_at IS NULL "
            f"AND id IN ({','.join('?' * len(ids))})",
            (utc_now_iso(), *ids),
        )
        self.events.log("unread_set_aside", {"count": cursor.rowcount})
        text = self.cfg.locale.service_text("attention_set_aside_done", count=cursor.rowcount)
        self.outbox.enqueue_text(f"set_aside:{action_id}", chat_id, text)

    async def attention_forever(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            self.send_attention()
            await sleep_or_stop(stop, ATTENTION_CHECK_SECONDS)

    async def send_daily_line(self, day: str) -> None:
        """The daily check (#858): the card says how things are, silently. The owner is written to only when something
        is wrong, and only about that."""
        chat_id = owner_service_chat(self.conn, self.cfg)
        if chat_id is None:
            return
        seen = await self._look()
        self._put_card(chat_id, seen.card)
        if seen.message is not None:
            self._send_with_buttons(f"daily:{day}", chat_id, seen.message)

    async def handle(self, update: dict[str, Any]) -> None:
        if "callback_query" in update:
            await self._press(update["callback_query"])
        elif "message" in update:
            await self._message(update["message"])

    async def _message(self, msg: dict[str, Any]) -> None:
        chat = msg.get("chat") or {}
        sender = msg.get("from") or {}
        if not self._is_owner(chat, sender):
            self._rejected(sender)
            return
        if self.on_text is not None and await self.on_text(msg):
            return
        words = (msg.get("text") or "").split()
        if words[:1] in (["/status"], ["/start"]):
            key = f"status:msg:{msg['message_id']}"
            if words[0] == "/start" and self._keeps_card():
                # a cleared chat begins so, and Telegram tells no bot of the clearing: an edit might be seen by nobody
                self._put_card(int(chat["id"]), (await self._look()).card, new=True, answer=key)
            else:
                await self.send_status(key)
            return
        if self.waits_for is not None and (said := self.waits_for(msg)) is not None:
            self.outbox.enqueue_text(
                f"service_reply:{msg['message_id']}", int(chat["id"]), said, int(msg["message_id"])
            )
            return
        # The buttons come with the reply, so a person who types "pause" finds Pause one tap away.
        self._send_with_buttons(
            f"service_reply:{msg['message_id']}",
            int(chat["id"]),
            self.cfg.locale.service_text("not_yet"),
            reply_to=int(msg["message_id"]),
        )

    async def _press(self, callback: dict[str, Any]) -> None:
        msg = callback.get("message") or {}
        chat = msg.get("chat") or {}
        sender = callback.get("from") or {}
        action_id = button_id(callback.get("data"))
        valid, expired, double_tap, stays = False, False, False, False
        action, outbound_key = "status", ""
        on_card = self._is_owner(chat, sender) and self._is_card(int(chat["id"]), msg.get("message_id"))
        if self._is_owner(chat, sender):
            row = self.conn.execute("SELECT * FROM button_action WHERE id=?", (action_id,)).fetchone()
            double_tap = row is not None and used_lately(row["used_at"], self.clock())  # #377
            if (
                row is not None
                and row["used_at"] is None
                and row["chat_id"] == chat.get("id")
                and self.outbox.message_id(str(row["outbound_key"])) == msg.get("message_id")
            ):
                outbound_key = str(row["outbound_key"])
                action = str(row["action"])
                stays = action.startswith(MODULE_ACTION) and action.endswith(f":{MODULE_DETAILS}")
                stays = stays or (action.startswith(OWN_ACTION) and action.count(":") == 1)
                stays = stays or action.startswith(MODULES_ACTION) or action == f"{SEARCH_ACTION}card"
                stays = stays or action == CHECK_ACTION
                expired = float(row["expires_at"]) <= self.clock()
                # one press per message: its other buttons are spent with it, and all of them go grey (#183), but for
                # a module's details, which decide nothing (#1144)
                claimed = 1
                if not stays:
                    claimed = self.conn.execute(
                        "UPDATE button_action SET used_at=? WHERE outbound_key=? AND used_at IS NULL "
                        "AND (? OR action NOT LIKE ?)",
                        (utc_now_iso(), outbound_key, expired, f"{MODULE_ACTION}%:{MODULE_DETAILS}"),
                    ).rowcount
                valid = claimed > 0 and not expired
                if not on_card and not stays:  # the card gets new ones with its text
                    self.outbox.retire_buttons(outbound_key, int(chat["id"]), None if expired else action_id)
        else:
            self._rejected(sender)
        nobody = action.startswith(OWN_ACTION) and self.on_own is None  # Core reads no links now
        nobody = nobody or (action.startswith(MODULES_ACTION) and self.on_modules is None)
        if action == CHECK_ACTION and self.on_upgrade is None:  # an older message's, pressed in the HOLD of a restore
            valid = False
        if on_card and (nobody or not valid):  # the card never keeps a dead button, it shows the status
            valid, action = True, "status"
        if valid and action.startswith((_UPGRADE_ACTION, _LATER_ACTION)):
            await self._answer_release(action, action_id, outbound_key, int(chat["id"]))
        elif valid and action == CHECK_ACTION:
            self._ask_for_updates(f"updates:{callback['id']}", int(chat["id"]))
        elif valid and action.startswith(_MODEL_ACTION):
            self._pick_model(action_id, outbound_key, int(chat["id"]), action.removeprefix(_MODEL_ACTION))
        elif valid and action.startswith(SET_ASIDE_ACTION):
            self._set_aside(action, action_id, int(chat["id"]))
        elif valid and action.startswith(MODULE_ACTION):
            key = f"module:{action_id}:{callback['id']}" if stays else f"module:{action_id}"
            await self._answer_press(key, int(chat["id"]), self.on_module, action, "module_gone")
        elif valid and action.startswith(MODULES_ACTION):
            key = f"modules:{action_id}:{callback['id']}"
            page = msg["message_id"] if action.startswith(MODULES_ACTION + MODULE_PAGE) else None  # turned in place
            await self._answer_press(key, int(chat["id"]), self.on_modules, action, "button_expired", page)
        elif valid and action.startswith(OWN_ACTION):
            key = f"own:{action_id}:{callback['id']}" if stays else f"own:{action_id}"
            await self._answer_press(key, int(chat["id"]), self.on_own, action, "button_expired")
        elif valid and action.startswith(SEARCH_ACTION):
            key = f"search:{action_id}:{callback['id']}" if stays else f"search:{action_id}"
            await self._answer_press(key, int(chat["id"]), self.on_search, action, "button_expired")
        elif valid and action == "restore_done" and self.on_restore_done is not None:
            self.outbox.enqueue_text(
                f"restore_left:{action_id}", int(chat["id"]), self.cfg.locale.service_text("restore_left")
            )
            self.on_restore_done()
        elif valid:
            if self.supervisor is not None and action == "pause":
                self.supervisor.pause()
            elif self.supervisor is not None and action == "resume" and self._held():
                self.supervisor.resume()  # one that runs, or starts, goes on: an alert's button stays for a week
            try:
                if on_card:
                    self._put_card(int(chat["id"]), (await self._look()).card)
                else:
                    await self.send_status(f"status:press:{action_id}")
            except Exception as exc:  # the press is still answered (stage 1b's deferred minor)
                self.events.log("status_failed", {"error": type(exc).__name__})
        if self.channel:
            if not valid and not double_tap and self._is_owner(chat, sender) and isinstance(msg.get("message_id"), int):
                thread = msg.get("message_thread_id") if msg.get("is_topic_message") is True else None
                self.outbox.enqueue_text(
                    f"expired:{chat['id']}:{msg['message_id']}",
                    int(chat["id"]),
                    self.cfg.locale.service_text("button_expired"),
                    reply_to=int(msg["message_id"]),
                    thread=thread if isinstance(thread, int) else None,
                )
            return
        try:
            await self.api.answer_callback_query(
                str(callback["id"]), None if valid else self.cfg.locale.service_text("button_expired")
            )
        except (TelegramError, NotSent, Ambiguous) as exc:
            self.events.log("service_answer_failed", {"error": type(exc).__name__})

    async def poll_forever(self, stop: asyncio.Event) -> None:
        offset: int | None = None
        backoff = 1.0
        conflicts = 0
        while not stop.is_set():
            try:
                updates = await until_stopped(stop, self.api.get_updates(offset, self.cfg.poll_timeout_seconds))
                backoff, conflicts = 1.0, 0
            except (Unauthorized, Conflict, BadRequest) as exc:
                if isinstance(exc, BadRequest) and exc.code != 404:  # 404: a token of no token's shape, a bad paste
                    self.events.log("service_poll_error", {"error": type(exc).__name__})
                    await sleep_or_stop(stop, backoff)
                    backoff = min(backoff * 2, 60.0)
                    continue
                self.events.log("service_channel_error", {"error": type(exc).__name__})
                conflicts = conflicts + 1 if isinstance(exc, Conflict) else 0
                if self.family is not None and (conflicts == 0 or conflicts >= CONFLICTS_TOLD):
                    why = "taken" if conflicts else "refused"
                    tell_dead(self.cfg, self.family, self.events, why, self.clock())
                await sleep_or_stop(stop, 60)
                continue
            except TooManyRequests as exc:
                await sleep_or_stop(stop, exc.retry_after or 1.0)
                continue
            except (NotSent, Ambiguous) as exc:
                self.events.log("service_poll_error", {"error": type(exc).__name__})
                await sleep_or_stop(stop, backoff)
                backoff = min(backoff * 2, 60.0)
                continue
            for update in updates or []:
                offset = int(update["update_id"]) + 1  # acknowledged with the next poll, handled or not
                try:
                    # Handling may wait on the documents folder; stopping Core must not wait with it.
                    await until_stopped(stop, self.handle(update))
                except Exception as exc:
                    # One bad update must neither stop the bot nor come back after every restart.
                    self.events.log("service_update_failed", {"update_id": offset - 1, "error": type(exc).__name__})
