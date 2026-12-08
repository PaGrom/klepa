"""The service bot: the owner's narrow channel for alerts, the status line and buttons
(docs/architecture.md: Service bot)."""

from __future__ import annotations

import asyncio
import secrets
import sqlite3
import time
from collections.abc import Awaitable, Callable
from typing import Any

from .aio import sleep_or_stop, until_stopped
from .config import Config, ConfigError
from .db import owner_service_chat, transaction
from .events import EventLog, utc_now_iso
from .gatekeeper.outbox import Outbox
from .health import Health, Probe
from .host.supervisor import GatewayState, Supervisor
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

BIND_CODE_BYTES = 16  # 128 bits
MODEL_GONE_SECONDS = 3600.0  # the offer of the account's models, at most once an hour
_MODEL_ACTION = "model:"
_LABEL_CHARS = 64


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
        self.on_restore_done: Callable[[], None] | None = None  # set in the HOLD of restore (stage 4c part 4B)
        # A model the account no longer has: its models as buttons, and the owner's press picks the next one
        # (2026-12-08). Klepa never picks a model itself.
        self.models: Callable[[], list[tuple[str, str]]] | None = None
        self.on_model_chosen: Callable[[str], None] | None = None
        self.owner = next(member for member in cfg.members if member.role == "owner")
        self._rejected_at: dict[int | None, float] = {}

    def _is_owner(self, chat: dict[str, Any], sender: dict[str, Any]) -> bool:
        bound = owner_service_chat(self.conn)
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
        held = self.supervisor.paused or self.supervisor.state is GatewayState.STOPPED
        return ["status", "resume" if held else "pause"]

    async def send_status(self, key: str) -> bool:
        """Queue the status line with fresh one-time buttons. Idempotent by key."""
        chat_id = owner_service_chat(self.conn)
        if chat_id is None:
            return False
        env = await asyncio.to_thread(self.health.environment)  # pmset may take its whole timeout
        text, _ = self.health.line(await self.probe(), env)
        return self._send_with_buttons(key, chat_id, text)

    def _send_with_buttons(
        self,
        key: str,
        chat_id: int,
        text: str,
        reply_to: int | None = None,
        *,
        rows: list[list[tuple[str, str]]] | None = None,
        alert: str | None = None,
    ) -> bool:
        """`rows` of (label, action); by default one row of the status actions. With `alert`, its class is marked sent
        in the same transaction."""
        if rows is None:
            rows = [[(self.cfg.locale.service_text(f"{action}_button"), action) for action in self._actions()]]
        buttons = [[(secrets.token_hex(16), label, action) for label, action in row] for row in rows]  # 128 bits each
        keyboard = [[{"text": label, "callback_data": action_id} for action_id, label, _ in row] for row in buttons]
        with transaction(self.conn):
            if not self.outbox.enqueue_text(key, chat_id, text, reply_to, reply_markup={"inline_keyboard": keyboard}):
                return False
            for row in buttons:
                for action_id, _, action in row:
                    self.conn.execute(
                        "INSERT INTO button_action(id, action, chat_id, outbound_key, expires_at) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (action_id, action, chat_id, key, self.clock() + BUTTON_TTL_SECONDS),
                    )
            if alert is not None:
                self._mark_alert(alert)
        return True

    def _mark_alert(self, name: str) -> None:
        self.conn.execute(
            "INSERT INTO alert_state(class, last_sent_at) VALUES (?, ?) "
            "ON CONFLICT(class) DO UPDATE SET last_sent_at=excluded.last_sent_at",
            (name, self.clock()),
        )

    async def offer_models(self, current: str) -> bool:
        """The account no longer has `current`: the models it offers now, one button each, at most once an hour. True
        when the offer was queued."""
        chat_id = owner_service_chat(self.conn)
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

    def send_restore_report(self, key: str, text: str) -> bool:
        """The report of a restore, with the button that leaves its HOLD. Idempotent by key."""
        chat_id = owner_service_chat(self.conn)
        if chat_id is None:
            return False
        return self._send_with_buttons(key, chat_id, text)

    async def send_daily_line(self, day: str) -> None:
        await self.send_status(f"daily:{day}")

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
        words = (msg.get("text") or "").split()
        if words[:1] in (["/status"], ["/start"]):
            await self.send_status(f"status:msg:{msg['message_id']}")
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
        action_id = str(callback.get("data") or "")
        valid = False
        action, outbound_key = "status", ""
        if self._is_owner(chat, sender):
            row = self.conn.execute("SELECT * FROM button_action WHERE id=?", (action_id,)).fetchone()
            if (
                row is not None
                and row["used_at"] is None
                and float(row["expires_at"]) > self.clock()
                and row["chat_id"] == chat.get("id")
                and self.outbox.message_id(str(row["outbound_key"])) == msg.get("message_id")
            ):
                claimed = self.conn.execute(
                    "UPDATE button_action SET used_at=? WHERE id=? AND used_at IS NULL", (utc_now_iso(), action_id)
                )
                valid = claimed.rowcount == 1
                action, outbound_key = str(row["action"]), str(row["outbound_key"])
        else:
            self._rejected(sender)
        if valid and action.startswith(_MODEL_ACTION):
            self._pick_model(action_id, outbound_key, int(chat["id"]), action.removeprefix(_MODEL_ACTION))
        elif valid and action == "restore_done" and self.on_restore_done is not None:
            self.outbox.enqueue_text(
                f"restore_left:{action_id}", int(chat["id"]), self.cfg.locale.service_text("restore_left")
            )
            self.on_restore_done()
        elif valid:
            if self.supervisor is not None and action == "pause":
                self.supervisor.pause()
            elif self.supervisor is not None and action == "resume":
                self.supervisor.resume()
            try:
                await self.send_status(f"status:press:{action_id}")
            except Exception as exc:  # the press is still answered (stage 1b's deferred minor)
                self.events.log("status_failed", {"error": type(exc).__name__})
        try:
            await self.api.answer_callback_query(
                str(callback["id"]), None if valid else self.cfg.locale.service_text("button_expired")
            )
        except (TelegramError, NotSent, Ambiguous) as exc:
            self.events.log("service_answer_failed", {"error": type(exc).__name__})

    async def poll_forever(self, stop: asyncio.Event) -> None:
        offset: int | None = None
        backoff = 1.0
        while not stop.is_set():
            try:
                updates = await until_stopped(stop, self.api.get_updates(offset, self.cfg.poll_timeout_seconds))
                backoff = 1.0
            except (Unauthorized, Conflict) as exc:
                self.events.log("service_channel_error", {"error": type(exc).__name__})
                await sleep_or_stop(stop, 60)
                continue
            except TooManyRequests as exc:
                await sleep_or_stop(stop, exc.retry_after or 1.0)
                continue
            except (NotSent, Ambiguous, BadRequest) as exc:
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
