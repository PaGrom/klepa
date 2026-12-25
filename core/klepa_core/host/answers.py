"""Quick answers (the owner, 2026-12-04): buttons under Klepa's question that can be answered in a word or two.

The model offers them in its turn; they go under its answer to the person's message (`QuickAnswers.attach`). A press is
the person's own message with the button's text, for the model like any other: the person's answer, never the
model's. The buttons of a message take one press, and any message of the person's own disables the chat's buttons.
"""

from __future__ import annotations

import secrets
import sqlite3
import time
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any

from ..buttons import button_id, callback_data
from ..gatekeeper.outbox import Outbox
from .turns import JOB_PREFIX

if TYPE_CHECKING:
    from ..gatekeeper.intake import Classified
    from .queue import HostQueue

ANSWER = "answer:"  # a button_action whose press is the person's message with this text
MAX_ANSWERS = 3
MAX_LENGTH = 30
TTL_SECONDS = 24 * 3600.0
OFFER_SECONDS = 600.0  # an offer whose answer never came is dropped
ROW_WIDTH = 40  # characters a phone's row holds, the pressed mark included (the owner's test, 2026-12-04)
ATTACHED = "answers:"  # the edit (1b-8) that put the buttons on OpenClaw's sent answer, by its key
PRESS_SPOOLED_AGO = 60.0  # a press's message is the replay's at once, past its spool grace


def answer_text(conn: sqlite3.Connection, press: dict[str, Any]) -> str | None:
    """The text of the quick answer a journaled press chose, or None when it is not one."""
    row = conn.execute("SELECT action FROM button_action WHERE id = ?", (button_id(press.get("data")),)).fetchone()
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
        self._offered: dict[tuple[int, int], tuple[float, list[str], str]] = {}
        # the last message OpenClaw sent into a chat after this one (ingress.read_last_sent); None: it is the last
        self.sent_after: Callable[[int, int], int | None] = lambda chat, message: None

    def offer(self, chat_id: int, reply_to: int, labels: Sequence[str], run: str = "") -> None:
        """The answer of this run of the model's to this message of the person's goes with these buttons."""
        self._offered[(chat_id, reply_to)] = (self.clock(), checked(labels), run)
        self._forget_stale()

    def take_back(self, chat_id: int, reply_to: int, run: str) -> None:
        """What this run offered under its answer to this message no longer fits it (#789)."""
        offer = self._offered.get((chat_id, reply_to))
        if offer is not None and offer[2] == run:
            del self._offered[(chat_id, reply_to)]

    def _forget_stale(self) -> None:
        stale = [key for key, (at, _, _) in self._offered.items() if self.clock() - at > OFFER_SECONDS]
        for key in stale:
            del self._offered[key]

    def answered_by(
        self, chat_id: int, reply_to: int, run: str, sent_message_id: int | None, in_parts: bool = False
    ) -> bool:
        """This run's answer was sent: what it offered goes on it (`attach`). What another run offered does not, and
        stays for that one's own answer (#383): an answer of a dead gateway may be told of after the second run's
        offer. `in_parts`: it may have gone as several messages, and OpenClaw names the first."""
        self._forget_stale()
        offer = self._offered.get((chat_id, reply_to))
        if offer is None or offer[2] != run:
            return False
        if in_parts and sent_message_id is not None and not self._others_answer(chat_id, run, offer[0]):
            sent_message_id = self.sent_after(chat_id, sent_message_id) or sent_message_id
        return self.attach(chat_id, reply_to, sent_message_id)

    def _others_answer(self, chat_id: int, run: str, since: float) -> bool:
        """Another turn of the chat went on since this one made its offer: the chat's last message may be its answer.
        A turn's end and its answer are told in either order, and the report of an answer may come late."""
        found = self.conn.execute(
            "SELECT 1 FROM host_run WHERE chat_id = ? AND run_id != ? AND substr(run_id, 1, ?) != ? "
            "AND ((ended_at IS NULL AND expires_at > ?) OR ended_at >= ? OR reply_sent_at >= ?)",
            (chat_id, run, len(JOB_PREFIX), JOB_PREFIX, since, since, since),
        ).fetchone()
        return found is not None

    def attach(self, chat_id: int, reply_to: int, sent_message_id: int | None) -> bool:
        """OpenClaw sent the model's answer to this message of the person's (1b-8, #350): the offered buttons go on
        it by Core's own edit, once. A press finds the message
        by the edit's key. Without its id there is nothing to put them on: a later part may bring one."""
        if sent_message_id is None:
            return False
        offer = self._offered.pop((chat_id, reply_to), None)
        if offer is None:
            return False
        buttons, markup = self._keyboard(offer[1])
        key = f"{ATTACHED}{chat_id}:{sent_message_id}"
        self.outbox.enqueue_unbutton(key, chat_id, sent_message_id, markup)
        self._register(buttons, chat_id, key)
        return True

    def _keyboard(self, labels: Sequence[str]) -> tuple[list[tuple[str, str]], dict[str, Any]]:
        buttons = [(secrets.token_hex(16), label) for label in labels]
        markup = {
            "inline_keyboard": rows(
                [{"text": label, "callback_data": callback_data(data)} for data, label in buttons], labels
            )
        }
        return buttons, markup

    def _register(self, buttons: list[tuple[str, str]], chat_id: int, key: str) -> None:
        for data, label in buttons:
            self.conn.execute(
                "INSERT INTO button_action(id, action, chat_id, outbound_key, expires_at) VALUES (?, ?, ?, ?, ?)",
                (data, ANSWER + label, chat_id, key, self.clock() + TTL_SECONDS),
            )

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
        self.conn.execute(  # no run of OpenClaw's brings it: the replay runs it on the person's session at once
            "UPDATE host_message SET spooled_at = ? WHERE source_update_id = ? AND spooled_at IS NULL",
            (self.clock() - PRESS_SPOOLED_AGO, update_id),
        )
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
        2026-12-04); Core's other buttons on the message stay as they were (the final review of stage 5, I3)."""
        self.outbox.retire_buttons(key, chat_id, pressed)
