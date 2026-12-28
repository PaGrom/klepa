"""Whose a paper out of a mail is (#986). The person who has the mail says so: with a button under Core's question, or
in words. What Core can tell by itself, from their words or from an answer they gave for the same sender and kind of
paper before, it does not ask. After a day without an answer the paper is theirs alone.

A paper is given to all only by the person: by a press, now or before, or by "for everyone" in their own message, when
the model too takes it for that. The model alone, which has read the mail, shares nothing."""

from __future__ import annotations

import asyncio
import re
import secrets
import sqlite3
import textwrap
import time
import unicodedata
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING

from .. import papers
from ..aio import sleep_or_stop
from ..buttons import BILL_ACTION, MAIL_ACTION, callback_data
from ..db import transaction
from ..events import EventLog
from ..gatekeeper.outbox import Outbox
from ..locale import Locale

if TYPE_CHECKING:
    from .bills import Bills

WAIT_SECONDS = 86_400.0
STEP_SECONDS = 60.0
BUTTON_SECONDS = 30 * 86_400.0  # longer than any wait: what counts is whether the paper still waits
NAME_CHARS = 60
LINE_CHARS = 300  # as long as a filing may write one
_ON_ITS_WAY = ("PENDING", "SENDING", "RETRY_WAIT")
_LINKED = re.compile(r"\S*://\S*|\S+@\S+|\bwww\.\S*", re.IGNORECASE)
_NUMBER = re.compile(r"\+?\d[\d ()./-]{5,}\d")
_DOT = re.compile(r"(?<=\w)[.\u3002](?=\w)")
_SIGNS = re.compile(r"[/\\@#<>|\"\u00ab\u00bb\u201c\u201d\u201e\u2039\u203a]")


def unfollowed(text: str) -> str:
    """A stranger's words on one line, with nothing in them that Telegram would make a link, a number to call or a
    command of, and no quotation marks, for they stand in some."""
    text = _LINKED.sub(" ", _seen(unicodedata.normalize("NFKC", text)))
    return unlinked(_NUMBER.sub(lambda found: "" if _is_phone(found[0]) else found[0], text))


def unlinked(text: str) -> str:
    """The same with its long numbers, by which a paper is looked for."""
    text = _LINKED.sub(" ", _seen(unicodedata.normalize("NFKC", text)))
    text = _DOT.sub(lambda dot: dot[0] if _between_digits(text, dot.start()) else " ", text)
    return " ".join(_SIGNS.sub(" ", text).split())


def named(file_name: str) -> str:
    """The file's name for the person: without its ending; "" when nothing of it is left."""
    return unfollowed(re.sub(r"\.\w{1,5}$", "", _seen(file_name)))[:NAME_CHARS].strip()


def _seen(text: str) -> str:
    return "".join(ch for ch in text if ch.isspace() or unicodedata.category(ch)[0] != "C")


def _is_phone(number: str) -> bool:
    digits = sum(ch.isdigit() for ch in number)
    return digits >= 10 or (number.startswith("+") and digits >= 7)


def _between_digits(text: str, at: int) -> bool:
    return text[at - 1].isdigit() and text[at + 1].isdigit()


class Whose:
    def __init__(
        self,
        conn: sqlite3.Connection,
        outbox: Outbox,
        locale: Locale,
        people: Mapping[int, str],
        events: EventLog,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.conn, self.outbox, self.locale, self.events, self.clock = conn, outbox, locale, events, clock
        self.chats = {person: chat for chat, person in people.items()}  # a member's private chat has their own id
        self.bills: Bills | None = None  # their questions are of another kind (bills.py)

    # ---- without a question ------------------------------------------------------------------------------------------
    def decide(self, person: str, sender: str | None, kind: str, says: str, for_all: bool) -> bool | None:
        """True: for all; False: theirs; None: they are asked. `for_all`: "for everyone" stands in their own message,
        and no other file was shared by it."""
        if says == "mine":
            self._forget(person, sender, kind, shared=True)
            return False
        if says == "everyone" and for_all:
            self._forget(person, sender, kind, shared=False)
            return True
        before = self._answered(person, sender, kind)
        if before is False:
            return False
        if says == "household" and before:
            return True
        return None

    def muted(self, person: str, sender: str | None) -> bool:
        """They pressed "not mine" for a bill of this sender."""
        found = self.conn.execute("SELECT 1 FROM mail_muted WHERE person_id = ? AND sender = ?", (person, sender))
        return found.fetchone() is not None

    def _answered(self, person: str, sender: str | None, kind: str) -> bool | None:
        row = self.conn.execute(
            "SELECT shared FROM mail_answer WHERE person_id = ? AND sender = ? AND kind = ?", (person, sender, kind)
        ).fetchone()
        return None if row is None else bool(row[0])

    def _forget(self, person: str, sender: str | None, kind: str, *, shared: bool) -> None:
        self.conn.execute(
            "DELETE FROM mail_answer WHERE person_id = ? AND sender = ? AND kind = ? AND shared = ?",
            (person, sender, kind, int(shared)),
        )

    # ---- the question ------------------------------------------------------------------------------------------------
    def ask(self, evidence_id: str) -> None:
        """Once for a paper that waits, whenever it is called."""
        row = self._paper(evidence_id)
        chat = None if row is None else self.chats.get(str(row["person_id"]))
        if row is None or chat is None or row["settled_at"] is not None or row["kind"] == "bill":
            return
        key, now = _key(evidence_id), self.clock()
        buttons = [(secrets.token_hex(16), choice) for choice in ("all", "mine")]
        line = [
            {"text": self.locale.text(f"mail_whose_{choice}"), "callback_data": callback_data(button)}
            for button, choice in buttons
        ]
        text = self.locale.text("mail_whose").format(paper=self.named(row), sender=self.sender(row))
        with transaction(self.conn):
            if not self.outbox.enqueue_text(key, chat, text, reply_markup={"inline_keyboard": [line]}):
                return
            for button, choice in buttons:
                self.conn.execute(
                    "INSERT INTO button_action(id, action, chat_id, outbound_key, expires_at) VALUES (?, ?, ?, ?, ?)",
                    (button, f"{MAIL_ACTION}{choice}:{evidence_id}", chat, key, now + BUTTON_SECONDS),
                )

    def pressed(self, button: sqlite3.Row, person_id: str | None) -> bool:
        """False: it is no question of theirs, or it was answered before."""
        if str(button["action"]).startswith(BILL_ACTION):
            return self.bills is not None and self.bills.pressed(button, person_id)
        choice, _, evidence_id = str(button["action"]).removeprefix(MAIL_ACTION).partition(":")
        row = self._paper(evidence_id)
        if row is None or person_id is None or row["person_id"] != person_id or choice not in ("all", "mine"):
            return False
        return self.settle(evidence_id, choice == "all", "press")

    def settle(self, evidence_id: str, shared: bool, how: str) -> bool:
        """`how`: press, words or clock. False: it was settled before."""
        row, now = self._paper(evidence_id), self.clock()
        if row is None:
            return False
        person = str(row["person_id"])
        with transaction(self.conn):
            if not papers.settle(self.conn, evidence_id, "shared" if shared else f"personal:{person}", now):
                return False
            if how == "press" and row["sender"] is not None:
                self.conn.execute(
                    "INSERT OR REPLACE INTO mail_answer(person_id, sender, kind, shared, at) VALUES (?, ?, ?, ?, ?)",
                    (person, row["sender"], row["kind"], int(shared), now),
                )
            told = "mail_whose_late" if how == "clock" else f"mail_whose_told_{'all' if shared else 'mine'}"
            self._answered_as(evidence_id, self.locale.text(told).format(paper=self.named(row)))
        self.events.log("mail_paper_settled", {"evidence_id": evidence_id, "shared": shared, "how": how})
        return True

    def closed(self, evidence_id: str) -> None:
        """They sent the same paper in the chat: where that went is the answer."""
        if self.bills is not None:
            self.bills.closed(evidence_id)
        key = _key(evidence_id)
        open_ = "SELECT 1 FROM button_action WHERE outbound_key = ? AND used_at IS NULL"
        if papers.waits(self.conn, evidence_id) or self.conn.execute(open_, (key,)).fetchone() is None:
            return
        row = self.conn.execute(
            "SELECT space_id, original_name, 'other' AS kind FROM evidence WHERE id = ?", (evidence_id,)
        ).fetchone()
        if row is None:  # it became a part of another record
            with transaction(self.conn):
                self.spent(key)
            return
        told = self.locale.text(f"mail_whose_told_{'all' if row['space_id'] == 'shared' else 'mine'}")
        with transaction(self.conn):
            self._answered_as(evidence_id, told.format(paper=self.named(row)))

    def spent(self, key: str) -> None:
        """No button of the question works any more, and one that has not left yet never does."""
        self.conn.execute(
            "UPDATE button_action SET used_at = ? WHERE outbound_key = ? AND used_at IS NULL", (str(self.clock()), key)
        )
        self.conn.execute(
            "UPDATE outbound SET state = 'FAILED', last_error = 'withdrawn' WHERE idempotency_key = ? "
            "AND state IN ('PENDING', 'RETRY_WAIT')",
            (key,),
        )

    def _answered_as(self, evidence_id: str, text: str) -> None:
        """The question becomes its answer; one that has not left yet never does."""
        key = _key(evidence_id)
        self.spent(key)
        sent = self.conn.execute(
            "SELECT chat_id, telegram_message_id FROM outbound WHERE idempotency_key = ?", (key,)
        ).fetchone()
        if sent is not None and sent["telegram_message_id"] is not None:
            self.outbox.enqueue_edit(f"{key}:answer", int(sent["chat_id"]), int(sent["telegram_message_id"]), text)

    # ---- the wait ----------------------------------------------------------------------------------------------------
    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            self.step()
            await sleep_or_stop(stop, STEP_SECONDS)

    def step(self) -> None:
        """Asks about what Core stopped over before it had asked; the day counts from when the question left."""
        if self.bills is not None:
            self.bills.step()
        for row in self.conn.execute(
            "SELECT p.evidence_id, p.person_id, p.asked_at, o.state FROM mail_paper p LEFT JOIN outbound o "
            "ON o.idempotency_key = 'mail_whose:' || p.evidence_id WHERE p.settled_at IS NULL AND p.kind != 'bill' "
            "ORDER BY p.created_at"
        ).fetchall():
            evidence_id, now = str(row["evidence_id"]), self.clock()
            if row["person_id"] not in self.chats:  # nobody to ask
                self.settle(evidence_id, False, "clock")
            elif row["asked_at"] is not None:
                if now - float(row["asked_at"]) >= WAIT_SECONDS:
                    self.settle(evidence_id, False, "clock")
            elif row["state"] is None:
                self.ask(evidence_id)
            elif row["state"] not in _ON_ITS_WAY:
                self.conn.execute("UPDATE mail_paper SET asked_at = ? WHERE evidence_id = ?", (now, evidence_id))
        for row in self.conn.execute(  # Core stopped after they sent the paper in the chat, before it said so here
            "SELECT DISTINCT substr(outbound_key, 12) AS evidence_id FROM button_action b WHERE used_at IS NULL "
            "AND outbound_key LIKE 'mail_whose:%' AND NOT EXISTS (SELECT 1 FROM mail_paper p "
            "WHERE 'mail_whose:' || p.evidence_id = b.outbound_key AND p.settled_at IS NULL)"
        ).fetchall():
            self.closed(str(row["evidence_id"]))

    # ---- its words ---------------------------------------------------------------------------------------------------
    def _paper(self, evidence_id: str) -> sqlite3.Row | None:
        row: sqlite3.Row | None = self.conn.execute(
            "SELECT p.*, e.original_name FROM mail_paper p JOIN evidence e ON e.id = p.evidence_id "
            "WHERE p.evidence_id = ?",
            (evidence_id,),
        ).fetchone()
        return row

    def named(self, row: sqlite3.Row) -> str:
        kind, name = self.locale.text(f"mail_kind_{row['kind']}"), named(str(row["original_name"] or ""))
        return self.locale.text("mail_paper").format(kind=kind, name=name) if name else kind

    def sender(self, row: sqlite3.Row) -> str:
        return sent_by(self.locale, row)


def sent_by(locale: Locale, row: sqlite3.Row) -> str:
    """Of a `mail_paper`: the address the mail service vouches for, else the name written there, marked so."""
    if row["sender"] is not None:
        return str(row["sender"])
    shown = unfollowed(str(row["shown"]))[:NAME_CHARS].strip()
    return locale.text("mail_from_unknown").format(name=shown) if shown else locale.text("mail_unknown")


def says(locale: Locale, conn: sqlite3.Connection, evidence_id: str, line: str) -> str:
    """What a model wrote after it read a paper of a mail, for a message of Klepa's: marked as the letter's."""
    row = conn.execute("SELECT sender, shown FROM mail_paper WHERE evidence_id = ?", (evidence_id,)).fetchone()
    sender = locale.text("mail_unknown") if row is None else sent_by(locale, row)
    return locale.text("mail_says").format(
        sender=sender, line=textwrap.shorten(unfollowed(line), LINE_CHARS, placeholder="\u2026")
    )


def _key(evidence_id: str) -> str:
    return f"mail_whose:{evidence_id}"
