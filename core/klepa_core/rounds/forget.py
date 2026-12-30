"""What the rounds hold in words goes with what was forgotten (#638): a find's text, wherever Core keeps it, the
questions that were put outside, and the wishes. A find can be forgotten by itself too. The settings stay: they hold
numbers, no words.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable
from datetime import UTC, datetime

from ..db import transaction
from ..events import EventLog
from ..knowledge import Refused, normalize
from ..no_longer import left_of
from .buttons import QUESTION, UNDO_SECONDS
from .still import Still, of_module
from .store import clear_sent

SWEEP_SECONDS = 3600.0  # what goes without an entry in that journal: a plan that was taken out
FIND = "find"  # the first part of the outbox's key, and of the id that forgets one


class Forgotten:
    def __init__(
        self, conn: sqlite3.Connection, still: Still, events: EventLog, *, clock: Callable[[], float] = time.time
    ) -> None:
        self.conn, self.still, self.events, self.clock = conn, still, events, clock
        self._swept: int | None = None  # the last entry of the privacy journal that was looked at
        self._at = 0.0

    def sweep(self) -> None:
        """At each tick; it reads the finds only when somebody has had something forgotten, or keeps it, since, and once
        an hour."""
        now = self.clock()
        self.conn.execute(  # a wish that was ended by a button may come back for a day
            "UPDATE round_interest SET words = '' WHERE words != '' AND ended_at < ?", (now - UNDO_SECONDS,)
        )
        last = int(self.conn.execute("SELECT COALESCE(MAX(seq), 0) FROM privacy_journal").fetchone()[0])
        if last == self._swept and now - self._at < SWEEP_SECONDS:
            return
        finds = self.conn.execute("SELECT * FROM find WHERE text IS NOT NULL").fetchall()
        gone = [row for row in finds if self._gone(row, now)]
        asked = [row for row in self._asked() if self._question_gone(row, now)]
        waits = [
            row
            for row in self.conn.execute("SELECT * FROM round_again WHERE questions != '[]'").fetchall()
            if not self._there(str(row["person_id"]), str(row["about"]))
        ]
        with transaction(self.conn):
            for row in gone:
                self._clear(row)
            for row in asked:
                self.conn.execute("UPDATE round_question SET words = NULL WHERE id = ?", (row["id"],))
            for row in waits:
                self.conn.execute("UPDATE round_again SET questions = '[]' WHERE id = ?", (row["id"],))
        self._swept, self._at = last, now
        if gone or asked or waits:
            self.events.log("rounds_forgot", {"finds": len(gone), "questions": len(asked) + len(waits)})

    # ---- what is gone ------------------------------------------------------------------------------------------------
    def _gone(self, row: sqlite3.Row, now: float) -> bool:
        person, made = str(row["person_id"]), datetime.fromtimestamp(row["made_at"], UTC).isoformat()
        keys = {str(row["about"]), *json.loads(row["also"] or "[]")}
        keys |= {
            str(one["key"])
            for one in self.conn.execute(
                "SELECT key FROM round_matter WHERE round_id = ? AND came = 'told'", (row["round_id"],)
            )
        }
        if not all(self._there(person, key) for key in keys):
            return True
        text = str(row["text"])
        return left_of(self.conn, person, f"{FIND}:{row['id']}", text, made, now) != text

    def _there(self, person: str, key: str) -> bool:
        """A letter is the module's own to keep, and a wish has its own end."""
        return of_module(key) is not None or key.startswith("wish:") or self.still.there(person, key)

    def _asked(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT q.*, r.person_id FROM round_question q JOIN round r ON r.id = q.round_id "
            "WHERE q.words IS NOT NULL AND r.state != 'running'"
        ).fetchall()

    def _question_gone(self, row: sqlite3.Row, now: float) -> bool:
        person, words = str(row["person_id"]), str(row["words"])
        if row["about"] is not None and not self._there(person, str(row["about"])):
            return True
        at = datetime.fromtimestamp(row["at"], UTC).isoformat()
        return left_of(self.conn, person, f"{FIND}:", words, at, now) != words

    # ---- by itself ---------------------------------------------------------------------------------------------------
    def find(self, person: str, item: str) -> None:
        """`find:<id>`, as `show` and the turn's prompt name it."""
        number = item.partition(":")[2]
        row = self.conn.execute("SELECT * FROM find WHERE id = ? AND person_id = ?", (number, person)).fetchone()
        if row is None:
            raise Refused("there is no such find of theirs")
        with transaction(self.conn):
            self._clear(row)
        self.events.log("find_forgotten", {})

    def words(self, person: str, words: str) -> None:
        """Inside a transaction: what they have forgotten by their own words is no wish any more either."""
        wanted = normalize(words)
        for row in self.conn.execute(
            "SELECT id, words FROM round_interest WHERE person_id = ? AND words != ''", (person,)
        ).fetchall():
            if wanted in normalize(str(row["words"])):
                self.conn.execute(
                    "UPDATE round_interest SET words = '', ended_at = COALESCE(ended_at, ?) WHERE id = ?",
                    (self.clock(), row["id"]),
                )

    def _clear(self, row: sqlite3.Row) -> None:
        """What it was about stays as a number, so that she does not come with the same again."""
        self.conn.execute(
            "UPDATE find SET text = NULL, do = NULL, also = NULL, source = NULL, "
            "why = CASE state WHEN 'waiting' THEN 'forgotten' ELSE why END, "
            "state = CASE state WHEN 'waiting' THEN 'dropped' ELSE state END WHERE id = ?",
            (row["id"],),
        )
        if row["state"] == "waiting":  # nobody was told
            self.conn.execute(
                "UPDATE round_matter SET came = 'looked' WHERE round_id = ? AND came = 'told'", (row["round_id"],)
            )
        self.conn.execute("UPDATE round_question SET words = NULL WHERE round_id = ?", (row["round_id"],))
        self.conn.execute(
            "UPDATE round_again SET questions = '[]' WHERE person_id = ? AND about = ?",
            (row["person_id"], row["about"]),
        )
        clear_sent(self.conn, "idempotency_key = ? OR idempotency_key = ? OR idempotency_key LIKE ?",
                   (f"{FIND}:{row['id']}", f"{QUESTION}:{row['id']}", f"{QUESTION}:{row['id']}:%"))  # fmt: skip
