"""The buttons under a find (#638): one to have it done, and whether it was of use. After "not for me" she asks what not
to write first about any more; the answer is a setting of theirs, which may be undone for a day.

The one to have it done is a quick answer: the press is the person's own message, and their turn does it.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from ..buttons import FIND_ACTION, callback_data
from ..db import transaction
from ..events import EventLog
from ..gatekeeper.outbox import Outbox
from ..host.answers import ANSWER
from ..host.answers import TTL_SECONDS as ANSWER_SECONDS
from ..locale import Locale
from .ask_town import SORT as TOWN
from .endings import ASKED_FOR
from .mine import QUIET_SORTS, mute, told_keys
from .still import sender_of
from .store import FORGOTTEN, withdraw

QUESTION = "find_no"  # the first part of the outbox's key of what she asks after "not for me"
BUTTON_SECONDS = 7 * 86400.0
UNDO_SECONDS = 86400.0
USEFUL, NOT = "useful", "not for me"  # `find.pressed`
DO_LABELS = {"put it down": "find_do_down", "remind me": "find_do_remind", "show it": "find_do_show"}
SENDER_CHARS = 60
LABEL_CHARS = 34  # what a button of a whole row shows on a phone

Row = list[tuple[str, str]]  # (label, action)


def sort_words(locale: Locale, sort: str) -> str:
    return locale.text(f"find_sort_{sort.replace(' ', '_')}")


class FindButtons:
    """`chats`: each member's Telegram id, whose private chat it is."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        outbox: Outbox,
        locale: Locale,
        chats: Mapping[str, int],
        events: EventLog,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.conn, self.outbox, self.locale, self.chats = conn, outbox, locale, chats
        self.events, self.clock = events, clock

    # ---- under a find ------------------------------------------------------------------------------------------------
    def under(self, row: sqlite3.Row) -> list[Row]:
        say, number = self.locale.text, row["id"]
        if row["sort"] == TOWN:  # she asks, and it takes an answer in words
            return [[(say("find_rather_not"), ANSWER + say("find_rather_not"))]]
        label = DO_LABELS.get(str(row["do"]))
        return [
            *([[(say(label), ANSWER + say(label))]] if label is not None else []),
            [(say("find_useful"), f"{FIND_ACTION}{number}:useful"), (say("find_not"), f"{FIND_ACTION}{number}:not")],
        ]

    def send(self, key: str, chat: int, text: str, rows: Sequence[Row], seconds: float = BUTTON_SECONDS) -> None:
        """Inside a transaction: the message, with its buttons registered under its key."""
        markup, made = self._keyboard(rows)
        self.outbox.enqueue_text(key, chat, text, reply_markup=markup)
        self._register(made, chat, key, seconds)

    @staticmethod
    def _keyboard(rows: Sequence[Row]) -> tuple[dict[str, Any] | None, list[tuple[str, str]]]:
        made, lines = [], []
        for row in rows:
            line = []
            for label, action in row:
                made.append((button := secrets.token_hex(16), action))
                line.append({"text": label, "callback_data": callback_data(button)})
            lines.append(line)
        return {"inline_keyboard": lines} if lines else None, made

    def _register(self, made: Sequence[tuple[str, str]], chat: int, key: str, seconds: float) -> None:
        for button, action in made:
            lives = min(seconds, ANSWER_SECONDS) if action.startswith(ANSWER) else seconds
            self.conn.execute(
                "INSERT INTO button_action(id, action, chat_id, outbound_key, expires_at) VALUES (?, ?, ?, ?, ?)",
                (button, action, chat, key, self.clock() + lives),
            )

    # ---- a press -----------------------------------------------------------------------------------------------------
    def pressed(self, button: sqlite3.Row, person: str | None) -> bool:
        """False: it is no find of theirs, or it was answered before."""
        number, _, choice = str(button["action"]).removeprefix(FIND_ACTION).partition(":")
        row = self.conn.execute("SELECT * FROM find WHERE id = ?", (number,)).fetchone()
        if row is None or person is None or row["person_id"] != person or person not in self.chats:
            return False
        with transaction(self.conn):
            if not self._spent(str(button["outbound_key"])):
                return False
            self.conn.execute(  # a press is final: no reaction changes it any more
                "UPDATE reaction SET applied = 0 WHERE kind = 'find' AND about = ?", (row["outbox_key"],)
            )
            if choice in ("useful", "not"):
                said = USEFUL if choice == "useful" else NOT
                self.conn.execute("UPDATE find SET pressed = ? WHERE id = ?", (said, number))
                if choice == "not" and (rows := self._choices(row, person)):
                    text = self.locale.text("find_what")
                    self.send(f"{QUESTION}:{number}", self.chats[person], text, rows)
            elif choice == "undo":
                self._undo(row, person)
            else:
                self._quiet(row, person, choice)
        if choice in ("useful", "not"):
            self.outbox.retire_buttons(str(button["outbound_key"]), self.chats[person], str(button["id"]))
        self.events.log("find_pressed", {"choice": choice, "sort": row["sort"]})
        return True

    def reacted(self, key: str, person: str, good: bool, applied: bool) -> bool:
        """A reaction under the find sent as `key` (#1255), in the caller's transaction. A good one is noted as "useful"
        and leaves the buttons, for a double tap is easily made; a bad one is "not for me", with its question. True:
        what is noted now is the reaction's. `applied`: it was so before, and no button was pressed since."""
        row = self.conn.execute("SELECT * FROM find WHERE outbox_key = ? AND state = 'sent'", (key,)).fetchone()
        if row is None or row["person_id"] != person or person not in self.chats or row["sort"] == TOWN:
            return False
        if row["why"] == FORGOTTEN or row["sent_at"] + BUTTON_SECONDS <= self.clock():
            return False
        muted = "SELECT 1 FROM taste WHERE find_id = ? AND undone_at IS NULL"  # in words, instead of by a button
        if self.conn.execute(muted, (row["id"],)).fetchone() is not None:
            return False
        open_ = self._open(key)
        if not open_ and not applied:  # a button was pressed
            return False
        said = USEFUL if good else NOT
        if row["pressed"] == said:
            return True
        number, chat = row["id"], self.chats[person]
        self.conn.execute("UPDATE find SET pressed = ? WHERE id = ?", (said, number))
        if not good or not open_:
            self._spent(key)
            choice = "useful" if good else "not"
            ticked = self.outbox.button_of(key, f"{FIND_ACTION}{number}:{choice}")
            self.outbox.retire_buttons(key, chat, ticked, anew=not open_)
        if good:
            self._ask_no_more(f"{QUESTION}:{number}", chat)
        elif open_ and (rows := self._choices(row, person)):  # asked once, however often they change it
            self.send(f"{QUESTION}:{number}", chat, self.locale.text("find_what"), rows)
        self.events.log("find_reacted", {"good": good, "sort": row["sort"]})
        return True

    def _open(self, key: str) -> bool:
        """Whether the find's own buttons under this message still work."""
        sql = "SELECT 1 FROM button_action WHERE outbound_key = ? AND used_at IS NULL AND action LIKE ?"
        return self.conn.execute(sql, (key, f"{FIND_ACTION}%")).fetchone() is not None

    def _ask_no_more(self, question: str, chat: int) -> None:
        """One that is just being sent has no id yet: it arrives as it is, and its buttons say that they are spent."""
        if self._spent(question):
            withdraw(self.conn, "idempotency_key = ?", (question,))  # one that has not left yet
            self.outbox.retire_buttons(question, chat)

    def _spent(self, key: str) -> bool:
        """None of the find's own buttons under this message works any more; the one to have it done still does."""
        sql = "UPDATE button_action SET used_at = ? WHERE outbound_key = ? AND used_at IS NULL AND action LIKE ?"
        return self.conn.execute(sql, (str(self.clock()), key, f"{FIND_ACTION}%")).rowcount > 0

    # ---- what not to write about -------------------------------------------------------------------------------------
    def _of(self, row: sqlite3.Row, person: str) -> dict[str, list[str]]:
        """What can be muted of this find, by the choice: at most one site, and a letter's sender before a site."""
        keys = [key for key in told_keys(self.conn, int(row["round_id"])) if not key.startswith("wish:")]
        found = {"this": keys} if keys else {}
        if row["interest_id"] is not None:
            found["wish"] = [str(row["interest_id"])]
        senders = [sender for key in keys if (sender := sender_of(self.conn, person, key)) is not None]
        sites = [str(site) for site in json.loads(row["source"] or "{}").get("sites", ())]
        if senders:
            found["sender"] = senders[:1]
        elif len(sites) == 1:
            found["site"] = sites
        if row["sort"] in QUIET_SORTS and row["sort"] != ASKED_FOR:
            found["sort"] = [str(row["sort"])]
        return found

    def _choices(self, row: sqlite3.Row, person: str) -> list[Row]:
        say = self.locale.text
        labels = {
            "this": "find_only_this",
            "site": "find_no_site",
            "sender": "find_no_sender",
            "wish": "find_no_wish",
        }
        rows = []
        for choice in self._of(row, person):
            if choice == "sort":
                label = say("find_no_sort").format(what=sort_words(self.locale, str(row["sort"])))
                label = label if len(label) <= LABEL_CHARS else say("find_no_such")
            else:
                label = say(labels[choice])
            rows.append([(label, f"{FIND_ACTION}{row['id']}:{choice}")])
        return rows

    def _quiet(self, row: sqlite3.Row, person: str, choice: str) -> None:
        values, now = self._of(row, person).get(choice, []), self.clock()
        if not values:
            return
        if choice == "wish":  # its words go when it cannot be undone any more (forget.py)
            self.conn.execute(
                "UPDATE round_interest SET ended_at = ? WHERE id = ? AND person_id = ? AND ended_at IS NULL",
                (now, values[0], person),
            )
        kind = {"this": "matter", "site": "sender", "sender": "sender", "sort": "sort"}.get(choice)
        for value in values if kind is not None else []:
            mute(self.conn, person, str(kind), value, int(row["id"]), now)
        fields = {"site": {"site": values[0]}, "sender": {"sender": values[0][:SENDER_CHARS]}}.get(choice, {})
        if choice == "sort":
            fields = {"what": sort_words(self.locale, values[0])}
        undo = [[(self.locale.text("find_undo"), f"{FIND_ACTION}{row['id']}:undo")]]
        self._answered(row, person, self.locale.text(f"find_said_{choice}").format(**fields), undo, choice)

    def _undo(self, row: sqlite3.Row, person: str) -> None:
        now = self.clock()
        self.conn.execute(
            "UPDATE taste SET undone_at = ? WHERE find_id = ? AND person_id = ? AND undone_at IS NULL",
            (now, row["id"], person),
        )
        if row["interest_id"] is not None:
            self.conn.execute(
                "UPDATE round_interest SET ended_at = NULL WHERE id = ? AND person_id = ? AND words != ''",
                (row["interest_id"], person),
            )
        self.conn.execute("UPDATE find SET pressed = NULL WHERE id = ?", (row["id"],))
        self._answered(row, person, self.locale.text("find_undone"), [], "undo")

    def _answered(self, row: sqlite3.Row, person: str, text: str, rows: Sequence[Row], how: str) -> None:
        """The question becomes its answer."""
        key, chat = f"{QUESTION}:{row['id']}", self.chats[person]
        if (message := self.outbox.message_id(key)) is None:  # whether it arrived was never known
            self.outbox.enqueue_text(f"{key}:{how}", chat, text)
            return
        markup, made = self._keyboard(rows)
        self.outbox.enqueue_edit(f"{key}:{how}", chat, message, text, markup)
        self._register(made, chat, key, UNDO_SECONDS)
