"""A find goes out of use with what was forgotten (#638), and so do the questions that were put outside for it: no turn
and no look is told of them any more. Nothing is erased, neither here nor in the chat. A find can be forgotten by itself
too; then she does not come back to what it was about. The settings stay.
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
from .ask_town import SORT as TOWN
from .buttons import QUESTION, UNDO_SECONDS
from .mine import mute, told_keys
from .still import Still, of_module
from .store import FORGOTTEN, withdraw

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
        finds = self.conn.execute(  # of one that was dropped nobody is told
            "SELECT * FROM find WHERE text IS NOT NULL AND state != 'dropped' AND why IS NOT ?", (FORGOTTEN,)
        ).fetchall()
        gone = [row for row in finds if self._gone(row, now)]
        asked = [row for row in self._asked() if self._question_gone(row, now)]
        waits = [
            row
            for row in self.conn.execute("SELECT * FROM round_again WHERE state = 'waiting'").fetchall()
            if not self._there(str(row["person_id"]), str(row["about"]))
        ]
        with transaction(self.conn):
            for row in gone:
                self._out(row)
            for row in asked:
                self.conn.execute("UPDATE round_question SET why = ? WHERE id = ?", (FORGOTTEN, row["id"]))
            for row in waits:
                self.conn.execute("UPDATE round_again SET state = 'dropped' WHERE id = ?", (row["id"],))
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
            "WHERE q.words IS NOT NULL AND q.state = 'asked' AND q.why IS NULL AND r.state != 'running'"
        ).fetchall()

    def _question_gone(self, row: sqlite3.Row, now: float) -> bool:
        person, words = str(row["person_id"]), str(row["words"])
        if row["about"] is not None and not self._there(person, str(row["about"])):
            return True
        at = datetime.fromtimestamp(row["at"], UTC).isoformat()
        return left_of(self.conn, person, f"{FIND}:", words, at, now) != words

    # ---- by itself ---------------------------------------------------------------------------------------------------
    def find(self, person: str, item: str) -> bool:
        """`find:<id>`, as `show` and the turn's prompt name it. She does not come back to what it was about. True: it
        was found for a wish of theirs, which she still watches for."""
        row = self._theirs(person, item)
        with transaction(self.conn):
            keys = self._about(row)
            self._out(row)
            for key in keys:  # with no find's number, which tells it from what they said under the find
                mute(self.conn, person, "matter", key, None, self.clock())
        self.events.log("find_forgotten", {})
        wish = "SELECT 1 FROM round_interest WHERE id = ? AND ended_at IS NULL"
        return self.conn.execute(wish, (row["interest_id"],)).fetchone() is not None

    def back(self, person: str, item: str) -> None:
        """One that they were sent is of use again, and so is what it was about."""
        row = self._theirs(person, item)
        if row["why"] != FORGOTTEN or row["state"] != "sent":
            raise Refused("it is not forgotten, or it was never sent")
        with transaction(self.conn):
            self.conn.execute("UPDATE find SET why = NULL WHERE id = ?", (row["id"],))
            if self._gone(row, self.clock()):
                raise Refused("what it was about is gone or forgotten itself: that has to come back first")
            self.conn.execute(
                "UPDATE round_question SET why = NULL WHERE round_id = ? AND state = 'asked'", (row["round_id"],)
            )
            for one in self._asked():
                if one["round_id"] == row["round_id"] and self._question_gone(one, self.clock()):
                    self.conn.execute("UPDATE round_question SET why = ? WHERE id = ?", (FORGOTTEN, one["id"]))
            for key in self._about(row):
                self.conn.execute(
                    "UPDATE taste SET undone_at = ? WHERE person_id = ? AND kind = 'matter' AND value = ? "
                    "AND find_id IS NULL AND undone_at IS NULL",
                    (self.clock(), person, key),
                )
        self.events.log("find_back", {})

    def _about(self, row: sqlite3.Row) -> list[str]:
        """The matters she does not come back to: a wish has its own end, and where they live is asked once anyway."""
        keys = [] if row["sort"] == TOWN else told_keys(self.conn, int(row["round_id"]))
        return [key for key in keys if not key.startswith("wish:")]

    def _theirs(self, person: str, item: str) -> sqlite3.Row:
        number = item.partition(":")[2]
        row = self.conn.execute("SELECT * FROM find WHERE id = ? AND person_id = ?", (number, person)).fetchone()
        if row is None:
            raise Refused("there is no such find of theirs")
        return row  # type: ignore[no-any-return]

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

    def _out(self, row: sqlite3.Row) -> None:
        """Out of use. What it was about stays noted as told, so that she does not come with the same again."""
        waits = row["state"] == "waiting"
        self.conn.execute(
            "UPDATE find SET why = ?, state = ? WHERE id = ?",
            (FORGOTTEN, "dropped" if waits else row["state"], row["id"]),
        )
        if waits:  # nobody was told
            self.conn.execute(
                "UPDATE round_matter SET came = 'looked' WHERE round_id = ? AND came = 'told'", (row["round_id"],)
            )
        self.conn.execute(
            "UPDATE round_question SET why = ? WHERE round_id = ? AND state = 'asked'", (FORGOTTEN, row["round_id"])
        )
        self.conn.execute(
            "UPDATE round_again SET state = 'dropped' WHERE person_id = ? AND about = ? AND state = 'waiting'",
            (row["person_id"], row["about"]),
        )
        withdraw(self.conn, "idempotency_key = ? OR idempotency_key = ? OR idempotency_key LIKE ?",
                 (f"{FIND}:{row['id']}", f"{QUESTION}:{row['id']}", f"{QUESTION}:{row['id']}:%"))  # fmt: skip
