"""A bill out of a mail (#986) is one anybody can write, so nothing is reminded of before its person pressed that it is
theirs; no words count, for the model that read the letter would pass them on. The next bill of a series, with the
accounts they said yes to, needs no press; one with another account is asked about, with that said.

"Not mine" puts the paper away, and a day later it is gone for good."""

from __future__ import annotations

import json
import secrets
import sqlite3
from collections.abc import Mapping
from datetime import date, datetime, time, timedelta, tzinfo
from pathlib import Path

from .. import filing, papers
from ..buttons import BILL_ACTION, callback_data
from ..db import transaction
from ..kept import day_word, names_day
from ..payments import sum_in
from ..processing.jobs import Jobs
from .payees import accounts
from .whose import BUTTON_SECONDS, Whose, named

TEXT_SECONDS = 600.0  # then the question goes without what the paper says
DAY = 86_400.0
AGAIN_AT = time(10, 0)
APART_SECONDS = 20 * 3600.0
type Markup = dict[str, list[list[dict[str, str]]]]
_PAPERS = (
    "SELECT p.*, e.original_name, e.space_id, e.state, e.sha256, e.incoming_path FROM mail_paper p "
    "JOIN evidence e ON e.id = p.evidence_id WHERE "
)


class Bills:
    def __init__(self, whose: Whose, jobs: Jobs, incoming_dir: Path, zone: tzinfo) -> None:
        self.whose, self.jobs, self.incoming_dir, self.zone = whose, jobs, incoming_dir, zone
        self.conn, self.outbox, self.locale, self.clock = whose.conn, whose.outbox, whose.locale, whose.clock

    # ---- each minute -------------------------------------------------------------------------------------------------
    def step(self) -> None:
        now = self.clock()
        for row in self._rows("p.refused_at <= ? AND e.incoming_path IS NOT NULL", now - DAY):
            self._erase(row)
        for row in self._rows("p.kind = 'bill' AND p.settled_at IS NULL AND p.refused_at IS NULL"):
            if row["person_id"] in self.whose.chats:
                self._look(row, now)
        for row in self._rows(
            "p.held_at IS NOT NULL AND p.accepted_at IS NULL AND p.settled_at IS NOT NULL AND p.again_at IS NULL "
            "AND e.state != 'deleted' AND NOT EXISTS (SELECT 1 FROM filing f WHERE f.evidence_id = p.evidence_id "
            "AND f.state IN ('queued', 'running'))"
        ):
            if row["person_id"] in self.whose.chats:
                self._ask_held(row, now)
        for row in self.conn.execute(  # Core stopped after they sent it in the chat, before it said so here
            "SELECT DISTINCT outbound_key FROM button_action WHERE used_at IS NULL AND substr(outbound_key, 1, ?) = ?",
            (len(BILL_ACTION), BILL_ACTION),
        ).fetchall():
            self.closed(str(row["outbound_key"]).removeprefix(BILL_ACTION).partition(":")[0])

    def _rows(self, where: str, *values: object) -> list[sqlite3.Row]:
        return self.conn.execute(f"{_PAPERS}{where} ORDER BY p.created_at, p.evidence_id", values).fetchall()

    def _look(self, row: sqlite3.Row, now: float) -> None:
        self._read_on(str(row["evidence_id"]))
        text, asked = _text(self.conn, str(row["evidence_id"])), row["asked_at"] is not None
        if text is None and not asked and now - float(row["created_at"]) < TEXT_SECONDS:
            return
        if text is not None and row["payees"] is None:  # read now, before the question or after it
            found = accounts(text)
            shared = self._of_a_series(row, found)
            if shared is not None:
                self._accept(row, shared, "series")
                return
            if asked and self._warning(row, found) != "mail_bill_other_account":
                _found(self.conn, row, text)
                return
        elif asked and not self._due_again(row, text, now):
            return
        self._ask(row, text, now)

    def _due_again(self, row: sqlite3.Row, text: str | None, now: float) -> bool:
        """Once more on the day before it is to be paid; when that is not known, on the second day."""
        if row["again_at"] is not None:
            return False
        first, due = float(row["asked_at"]), _due(row, text)
        day = datetime.fromtimestamp(first, self.zone).date() + timedelta(days=2)
        if due is not None:
            day = due - timedelta(days=1)
        moment = datetime.combine(day, AGAIN_AT, self.zone).timestamp()
        return moment - first >= APART_SECONDS and now >= moment

    # ---- what they said yes to before --------------------------------------------------------------------------------
    def _of_a_series(self, row: sqlite3.Row, found: frozenset[str]) -> bool | None:
        """Whose the bills with all of these accounts are; None: it is no such bill, so they are asked."""
        accepted = _accepted(self.conn, row)
        whose = {accepted.get(account) for account in found}
        return next(iter(whose)) if len(whose) == 1 else None

    def _warning(self, row: sqlite3.Row, found: frozenset[str] | None) -> str | None:
        """`found`: None when the paper is not read, or not all of it; nothing is said of its accounts then."""
        accepted = _accepted(self.conn, row)
        if found is None or not accepted or (found and found <= accepted.keys()):
            return None
        return "mail_bill_other_account" if found else "mail_bill_no_account"

    # ---- the question ------------------------------------------------------------------------------------------------
    def _ask(self, row: sqlite3.Row, text: str | None, now: float, *, into: str | None = None) -> None:
        """`into`: the message that becomes the question again. Else a new one, and an earlier one loses its buttons."""
        evidence_id, chat = str(row["evidence_id"]), self.whose.chats[str(row["person_id"])]
        asked = self._asks(row, text)
        with transaction(self.conn):
            choices = ("all", "mine", "no")
            if into is None:
                for earlier in self._open(evidence_id):
                    self._disarm(earlier)
                self._send(evidence_id, chat, asked, choices, now)
            else:
                markup, ids = self._drawn(choices)
                self._rewrite(into, asked, markup)
                self._arm(into, chat, evidence_id, ids, now)
            _found(self.conn, row, text)
            self.conn.execute(
                "UPDATE mail_paper SET again_at = CASE WHEN asked_at IS NULL THEN again_at ELSE ?1 END, "
                "asked_at = COALESCE(asked_at, ?1) WHERE evidence_id = ?2",
                (now, evidence_id),
            )

    def _ask_held(self, row: sqlite3.Row, now: float) -> None:
        """Once: a paper kept as another kind has something to pay in it."""
        evidence_id, text = str(row["evidence_id"]), _text(self.conn, str(row["evidence_id"]))
        paper = self._until(row, text, self.whose.named(row))
        head = self.locale.text("mail_held").format(paper=paper, sender=self.whose.sender(row))
        warning = self._warning(row, None if text is None else accounts(text))
        asked = [head, *([] if warning is None else [self.locale.text(warning)]), self.locale.text("mail_held_ask")]
        with transaction(self.conn):
            self._send(evidence_id, self.whose.chats[str(row["person_id"])], "\n\n".join(asked), ("yes", "stay"), now)
            _found(self.conn, row, text)
            self.conn.execute("UPDATE mail_paper SET again_at = ? WHERE evidence_id = ?", (now, evidence_id))

    def _send(self, evidence_id: str, chat: int, text: str, choices: tuple[str, ...], now: float) -> None:
        key, (markup, ids) = self._new_key(evidence_id), self._drawn(choices)
        self.outbox.enqueue_text(key, chat, text, reply_markup=markup)
        self._arm(key, chat, evidence_id, ids, now)

    def _until(self, row: sqlite3.Row, text: str | None, bill: str) -> str:
        due, today = _due(row, text), datetime.fromtimestamp(self.clock(), self.zone).date()
        if due is None:
            return bill
        day = day_word(self.locale, due, today, plain=True)
        return self.locale.text("mail_bill_until").format(bill=bill, day=day)

    def _asks(self, row: sqlite3.Row, text: str | None) -> str:
        words = self.locale.text
        given = str(row["sum"] or "").strip()
        name = named(str(row["original_name"] or ""))  # alone, for the line says already that it is a bill
        bill = words("mail_bill_named").format(name=name) if name else words("mail_bill_nameless")
        if text is not None and sum_in(text, given):
            bill = given
        bill = self._until(row, text, bill)
        warning = self._warning(row, None if text is None else accounts(text))
        head = words("mail_bill").format(bill=bill, sender=self.whose.sender(row))
        return "\n\n".join([head, *([] if warning is None else [words(warning)]), words("mail_bill_ask")])

    def _new_key(self, evidence_id: str) -> str:
        number = 1
        while self.conn.execute(
            "SELECT 1 FROM outbound WHERE idempotency_key = ?1 UNION ALL "
            "SELECT 1 FROM button_action WHERE outbound_key = ?1",
            (f"{BILL_ACTION}{evidence_id}:{number}",),
        ).fetchone():
            number += 1
        return f"{BILL_ACTION}{evidence_id}:{number}"

    def _drawn(self, choices: tuple[str, ...]) -> tuple[Markup, dict[str, str]]:
        """The buttons as the message carries them, one under the other, and the id of each."""
        ids = {choice: secrets.token_hex(16) for choice in choices}
        lines = [
            [{"text": self.locale.text(f"mail_bill_{choice}"), "callback_data": callback_data(button)}]
            for choice, button in ids.items()
        ]
        return {"inline_keyboard": lines}, ids

    def _arm(self, key: str, chat: int, evidence_id: str, ids: Mapping[str, str], now: float) -> None:
        self.conn.executemany(
            "INSERT INTO button_action(id, action, chat_id, outbound_key, expires_at) VALUES (?, ?, ?, ?, ?)",
            [
                (button, f"{BILL_ACTION}{choice}:{evidence_id}", chat, key,
                 now + (DAY if choice == "back" else BUTTON_SECONDS))
                for choice, button in ids.items()
            ],
        )  # fmt: skip

    def _open(self, evidence_id: str) -> list[str]:
        rows = self.conn.execute(
            "SELECT DISTINCT outbound_key FROM button_action WHERE used_at IS NULL AND substr(outbound_key, 1, ?) = ?",
            (len(f"{BILL_ACTION}{evidence_id}:"), f"{BILL_ACTION}{evidence_id}:"),
        ).fetchall()
        return [str(row["outbound_key"]) for row in rows]

    def _disarm(self, key: str) -> None:
        sent = self.conn.execute("SELECT payload FROM outbound WHERE idempotency_key = ?", (key,)).fetchone()
        self.whose.spent(key)
        if sent is not None:
            self._rewrite(key, str(json.loads(sent["payload"])["text"]), None)

    def _rewrite(self, key: str, text: str, markup: Markup | None) -> None:
        """The message says this from now on; one that has not left yet never does."""
        sent = self.conn.execute(
            "SELECT chat_id, telegram_message_id FROM outbound WHERE idempotency_key = ?", (key,)
        ).fetchone()
        if sent is None or sent["telegram_message_id"] is None:
            return
        number = self.conn.execute(
            "SELECT COUNT(*) FROM outbound WHERE substr(idempotency_key, 1, ?) = ?", (len(key) + 1, f"{key}:")
        ).fetchone()[0]
        self.outbox.enqueue_edit(
            f"{key}:{number}", int(sent["chat_id"]), int(sent["telegram_message_id"]), text, reply_markup=markup
        )

    # ---- the press ---------------------------------------------------------------------------------------------------
    def pressed(self, button: sqlite3.Row, person_id: str | None) -> bool:
        """False: it is no question of theirs, or it was answered before."""
        choice, _, evidence_id = str(button["action"]).removeprefix(BILL_ACTION).partition(":")
        row = next(iter(self._rows("p.evidence_id = ?", evidence_id)), None)
        if row is None or person_id is None or row["person_id"] != person_id or button["used_at"] is not None:
            return False
        if choice == "back":
            return self._bring_back(row, str(button["outbound_key"]))
        if choice in ("yes", "stay"):
            return self._told_of_held(row, choice == "yes", str(button["outbound_key"]))
        if row["refused_at"] is not None or row["settled_at"] is not None:
            return False
        if choice in ("all", "mine"):
            return self._accept(row, choice == "all", "press")
        return choice == "no" and self._put_away(row, str(button["outbound_key"]))

    def _accept(self, row: sqlite3.Row, shared: bool, how: str) -> bool:
        evidence_id, person, now = str(row["evidence_id"]), str(row["person_id"]), self.clock()
        with transaction(self.conn):
            if not papers.settle(self.conn, evidence_id, "shared" if shared else f"personal:{person}", now):
                return False
            self.conn.execute("UPDATE mail_paper SET accepted_at = ? WHERE evidence_id = ?", (now, evidence_id))
            if how == "press" and row["sender"] is not None:
                self._knows(row, shared, now)
            told = self.locale.text(f"mail_whose_told_{'all' if shared else 'mine'}")
            for key in self._open(evidence_id):
                self.whose.spent(key)
                self._rewrite(key, told.format(paper=self.whose.named(row)), None)
        self.whose.events.log("mail_paper_settled", {"evidence_id": evidence_id, "shared": shared, "how": how})
        return True

    def _told_of_held(self, row: sqlite3.Row, yes: bool, key: str) -> bool:
        evidence_id, now = str(row["evidence_id"]), self.clock()
        if row["held_at"] is None or row["accepted_at"] is not None or row["state"] == "deleted":
            return False
        with transaction(self.conn):
            if yes:
                self.conn.execute("UPDATE mail_paper SET accepted_at = ? WHERE evidence_id = ?", (now, evidence_id))
                if row["sender"] is not None:
                    self._knows(row, row["space_id"] == "shared", now)
                filing.again(self.conn, evidence_id, now)
            self.whose.spent(key)
            told = self.locale.text(f"mail_held_told_{'yes' if yes else 'stay'}")
            self._rewrite(key, told.format(paper=self.whose.named(row)), None)
        self.whose.events.log("mail_held_answered", {"evidence_id": evidence_id, "yes": yes})
        return True

    def _knows(self, row: sqlite3.Row, shared: bool, now: float) -> None:
        person, sender = str(row["person_id"]), str(row["sender"])
        self.conn.executemany(
            "INSERT OR REPLACE INTO mail_payee(person_id, sender, account, shared, at) VALUES (?, ?, ?, ?, ?)",
            [(person, sender, account, int(shared), now) for account in json.loads(row["payees"] or "[]")],
        )
        self.conn.execute("DELETE FROM mail_muted WHERE person_id = ? AND sender = ?", (person, sender))

    def closed(self, evidence_id: str) -> None:
        """They sent the same paper in the chat: where that went is the answer."""
        keys = self._open(evidence_id)
        if not keys or self._rows("p.evidence_id = ?", evidence_id):
            return
        row = self.conn.execute(
            "SELECT space_id, original_name, 'bill' AS kind FROM evidence WHERE id = ?", (evidence_id,)
        ).fetchone()
        with transaction(self.conn):
            for key in keys:
                self.whose.spent(key)
                if row is not None:  # else it became a part of another record
                    told = self.locale.text(f"mail_whose_told_{'all' if row['space_id'] == 'shared' else 'mine'}")
                    self._rewrite(key, told.format(paper=self.whose.named(row)), None)

    # ---- not mine ----------------------------------------------------------------------------------------------------
    def _put_away(self, row: sqlite3.Row, key: str) -> bool:
        evidence_id, now = str(row["evidence_id"]), self.clock()
        with transaction(self.conn):
            self.jobs.cancel_rows([evidence_id])  # a result that comes yet is dropped
            papers.put_away(self.conn, evidence_id, now)
            if row["sender"] is not None:
                self.conn.execute(
                    "INSERT OR REPLACE INTO mail_muted(person_id, sender, at) VALUES (?, ?, ?)",
                    (row["person_id"], row["sender"], now),
                )
            self.whose.spent(key)
            told = self.locale.text("mail_bill_refused").format(paper=self.whose.named(row))
            markup, ids = self._drawn(("back",))
            self._rewrite(key, told, markup)
            self._arm(key, self.whose.chats[str(row["person_id"])], evidence_id, ids, now)
        self.whose.events.log("mail_bill_refused", {"evidence_id": evidence_id})
        return True

    def _bring_back(self, row: sqlite3.Row, key: str) -> bool:
        evidence_id, person, now = str(row["evidence_id"]), str(row["person_id"]), self.clock()
        if row["refused_at"] is None or now - float(row["refused_at"]) >= DAY:
            return False
        if papers.already(self.conn, person, str(row["sha256"])) is not None:  # it came anew meanwhile
            return False
        with transaction(self.conn):
            papers.bring_back(self.conn, evidence_id)
            self.conn.execute("DELETE FROM mail_muted WHERE person_id = ? AND sender = ?", (person, row["sender"]))
            self.whose.spent(key)
        self._read_on(evidence_id)
        [row] = self._rows("p.evidence_id = ?", evidence_id)
        self._ask(row, _text(self.conn, evidence_id), now, into=key)
        self.whose.events.log("mail_bill_brought_back", {"evidence_id": evidence_id})
        return True

    def _read_on(self, evidence_id: str) -> None:
        """Its reading was stopped when it was put away, and it is back; also when Core stopped in between."""
        stopped = "SELECT 1 FROM job WHERE evidence_id = ? AND state = 'cancelled'"
        if self.conn.execute(stopped, (evidence_id,)).fetchone():
            self.jobs.requeue(evidence_id)

    def _erase(self, row: sqlite3.Row) -> None:
        """The files first: a stop in the middle is taken up again, for the record still names them."""
        evidence_id, digest = str(row["evidence_id"]), str(row["sha256"])
        pictures = self.conn.execute("SELECT path FROM thumb WHERE sha256 = ?", (digest,)).fetchall()
        others = self.conn.execute(
            "SELECT 1 FROM evidence WHERE sha256 = ? AND id != ? AND state != 'deleted'", (digest, evidence_id)
        ).fetchone()
        (self.incoming_dir / str(row["incoming_path"])).unlink(missing_ok=True)
        if others is None and self.jobs.pictures_dir is not None:
            for picture in pictures:
                (self.jobs.pictures_dir / str(picture["path"])).unlink(missing_ok=True)
        with transaction(self.conn):
            if others is None:
                self.conn.execute("DELETE FROM thumb WHERE sha256 = ?", (digest,))
            for key in self._open(evidence_id):  # it cannot be brought back any more
                self.whose.spent(key)
                self._rewrite(key, self.locale.text("mail_bill_refused").format(paper=self.whose.named(row)), None)
            papers.erase(self.conn, evidence_id)
        self.whose.events.log("mail_bill_erased", {"evidence_id": evidence_id})


def _accepted(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, bool]:
    """The accounts they pressed yes for in bills of this paper's sender, and whether for all."""
    rows = conn.execute(
        "SELECT account, shared FROM mail_payee WHERE person_id = ? AND sender = ?", (row["person_id"], row["sender"])
    ).fetchall()
    return {str(one["account"]): bool(one["shared"]) for one in rows}


def _text(conn: sqlite3.Connection, evidence_id: str) -> str | None:
    """None until all of it is read, and when some of it never was: a page that could not be read may hold another
    account."""
    unread = conn.execute(
        "SELECT 1 FROM job WHERE evidence_id = ?1 AND (state != 'done' OR note IS NOT NULL) "
        "UNION ALL SELECT 1 FROM reading WHERE evidence_id = ?1 AND state IN ('queued', 'running') "
        "UNION ALL SELECT 1 FROM scan_page s WHERE s.evidence_id = ?1 AND NOT EXISTS (SELECT 1 FROM evidence_text t "
        "WHERE t.evidence_id = s.evidence_id AND t.page = s.page)",
        (evidence_id,),
    ).fetchone()
    pages = conn.execute(
        "SELECT text FROM evidence_text WHERE evidence_id = ? ORDER BY page", (evidence_id,)
    ).fetchall()
    return None if unread else "\n".join(str(page["text"]) for page in pages) or None


def _found(conn: sqlite3.Connection, row: sqlite3.Row, text: str | None) -> None:
    """In the transaction of what follows from it: until then the paper counts as not looked at."""
    if text is not None:
        conn.execute(
            "UPDATE mail_paper SET payees = ? WHERE evidence_id = ?",
            (json.dumps(sorted(accounts(text))), row["evidence_id"]),
        )


def is_of_a_series(conn: sqlite3.Connection, row: sqlite3.Row) -> bool:
    """Of a `mail_paper`: it has accounts, and they said yes to all of them in bills of its sender."""
    found = accounts(_text(conn, str(row["evidence_id"])) or "")
    return bool(found) and found <= _accepted(conn, row).keys()


def _due(row: sqlite3.Row, text: str | None) -> date | None:
    """The day the model named, when the paper says it."""
    try:
        due = date.fromisoformat(str(row["due_on"] or ""))
    except ValueError:
        return None
    return due if text is not None and names_day(text, due) else None
