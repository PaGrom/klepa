"""Quick answers (the owner, 2026-12-04): buttons under Klepa's question that can be answered in a word or two.

The model offers them in its turn; they go under its answer to the person's message (`HostOutbox.addenda`). A press is
the person's own message with the button's text, for the model like any other: the person's answer, never the
model's. The buttons of a message take one press, and any message of the person's own disables the chat's buttons.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
import time
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any

from ..gatekeeper.outbox import Outbox
from .outbox import Addendum

if TYPE_CHECKING:
    from ..gatekeeper.intake import Classified
    from .queue import HostQueue

ANSWER = "answer:"  # a button_action whose press is the person's message with this text
MAX_ANSWERS = 3
MAX_LENGTH = 30
TTL_SECONDS = 24 * 3600.0
OFFER_SECONDS = 600.0  # an offer whose answer never came is dropped
ROW_WIDTH = 40  # characters a phone's row holds, the pressed mark included (the owner's test, 2026-12-04)


def answer_text(conn: sqlite3.Connection, press: dict[str, Any]) -> str | None:
    """The text of the quick answer a journaled press chose, or None when it is not one."""
    row = conn.execute("SELECT action FROM button_action WHERE id = ?", (str(press.get("data") or ""),)).fetchone()
    action = None if row is None else str(row[0])
    return action[len(ANSWER) :] if action is not None and action.startswith(ANSWER) else None


def checked(labels: Sequence[str]) -> list[str]:
    """At most three short answers, each of a few words."""
    cleaned = [" ".join(str(label).split()) for label in labels]
    if not cleaned or len(cleaned) > MAX_ANSWERS or any(not label or len(label) > MAX_LENGTH for label in cleaned):
        raise ValueError(f"1 to {MAX_ANSWERS} answers, each 1 to {MAX_LENGTH} characters")
    return list(dict.fromkeys(cleaned))


def rows(buttons: list[dict[str, Any]], labels: Sequence[str]) -> list[list[dict[str, Any]]]:
    """All in one row when each fits its share of a phone's width, marked or not; otherwise one to a row."""
    if (max(len(label) for label in labels) + 2) * len(labels) <= ROW_WIDTH:
        return [buttons]
    return [[button] for button in buttons]


class QuickAnswers:
    def __init__(
        self,
        conn: sqlite3.Connection,
        outbox: Outbox,
        queue: HostQueue | None,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.conn = conn
        self.outbox = outbox  # the family bot's: the buttons go from a message Core took
        self.queue = queue  # a press reaches the model as the person's message
        self.clock = clock
        self._offered: dict[tuple[int, int], tuple[float, list[str]]] = {}

    def offer(self, chat_id: int, reply_to: int, labels: Sequence[str]) -> None:
        """The model's answer to this message of the person's goes with these buttons."""
        self._offered[(chat_id, reply_to)] = (self.clock(), checked(labels))
        stale = [key for key, (at, _) in self._offered.items() if self.clock() - at > OFFER_SECONDS]
        for key in stale:
            del self._offered[key]

    def addendum(self, chat_id: int, reply_to: int | None) -> Addendum | None:
        """The offered buttons for the model's answer to this message, once."""
        offer = self._offered.pop((chat_id, reply_to), None) if reply_to is not None else None
        if offer is None:
            return None
        buttons = [(secrets.token_hex(16), label) for label in offer[1]]
        markup = {
            "inline_keyboard": rows([{"text": label, "callback_data": data} for data, label in buttons], offer[1])
        }

        def placed(key: str) -> None:  # in the transaction that queues the message: a press finds it by its key
            for data, label in buttons:
                self.conn.execute(
                    "INSERT INTO button_action(id, action, chat_id, outbound_key, expires_at) VALUES (?, ?, ?, ?, ?)",
                    (data, ANSWER + label, chat_id, key, self.clock() + TTL_SECONDS),
                )

        return Addendum("", markup=markup, placed=placed)

    def pressed(self, button: sqlite3.Row, c: Classified, update_id: int) -> bool:
        """The press is the person's message with the button's text; the message's buttons are spent and go."""
        if self.queue is None or c.chat_id is None or c.message_id is None or c.from_id != c.chat_id:
            return False
        spent = self.conn.execute(
            "UPDATE button_action SET used_at = ? WHERE outbound_key = ? AND action LIKE ? AND used_at IS NULL",
            (str(self.clock()), button["outbound_key"], ANSWER + "%"),
        ).rowcount
        if not spent:
            return False
        self._mark(str(button["outbound_key"]), c.chat_id, str(button["id"]))
        self.queue.enqueue(update_id, c.chat_id, c.message_id, c.from_id, int(self.clock()))
        return True

    def withdraw(self, chat_id: int) -> int:
        """The person wrote: the chat's quick answers no one pressed are disabled."""
        keys = [
            str(row[0])
            for row in self.conn.execute(
                "SELECT DISTINCT outbound_key FROM button_action WHERE chat_id = ? AND action LIKE ? "
                "AND used_at IS NULL",
                (chat_id, ANSWER + "%"),
            )
        ]
        for key in keys:
            self.conn.execute(
                "UPDATE button_action SET used_at = ? WHERE outbound_key = ? AND action LIKE ? AND used_at IS NULL",
                (str(self.clock()), key, ANSWER + "%"),
            )
            self._mark(key, chat_id, None)  # in sight, disabled, none marked (the owner, 2026-12-04)
        return len(keys)

    def _mark(self, key: str, chat_id: int, pressed: str | None) -> None:
        """The answered question keeps its buttons in sight, disabled, the pressed one marked (the owner,
        2026-12-04)."""
        message_id = self.outbox.message_id(key)
        if message_id is None:
            return
        buttons, labels = [], []
        for row in self.conn.execute(
            "SELECT id, action FROM button_action WHERE outbound_key = ? AND action LIKE ? ORDER BY rowid",
            (key, ANSWER + "%"),
        ):
            label = str(row["action"])[len(ANSWER) :]
            labels.append(label)
            if row["id"] == pressed:
                buttons.append({"text": f"✓ {label}", "disabled": {}, "style": "success"})
            else:
                buttons.append({"text": label, "disabled": {}})
        keyboard = rows(buttons, labels)
        # Core's other buttons on the same message (a workflow's, a reminder's question) stay as they were (the final
        # review of stage 5, I3)
        sent = self.conn.execute("SELECT payload FROM outbound WHERE idempotency_key = ?", (key,)).fetchone()
        mine = {
            str(row[0])
            for row in self.conn.execute(
                "SELECT id FROM button_action WHERE outbound_key = ? AND action LIKE ?", (key, ANSWER + "%")
            )
        }
        for line in (json.loads(sent[0]).get("reply_markup") or {}).get("inline_keyboard", []) if sent else []:
            others = [button for button in line if button.get("callback_data") not in mine]
            if others:
                keyboard.append(others)
        self.outbox.enqueue_unbutton(f"answered:{key}", chat_id, message_id, {"inline_keyboard": keyboard})
