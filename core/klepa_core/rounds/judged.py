"""Which texts give away what somebody keeps to themselves, each judged once (#1260).

Every pass of a look asks it of everything the person may see: a thousand texts against all that they keep, some ten
times a look. So the answer is kept, by a digest of the text, for no word of it shall stay here. When they keep one
thing more, a text is held against that one alone; when something goes, what gave something away is asked anew.
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass, field

from ..knowledge import Said
from ..still_says import gives_away

MOST = 50_000  # texts of one person


@dataclass
class _Of:
    """One person's: what they keep by its digest, each with the number of the change that brought it, and of each text
    the change up to which it was judged; None: it gives something away."""

    state: tuple[int, int] | None = None  # of the data, when it was read
    change: int = 0
    keeps: dict[bytes, int] = field(default_factory=dict)
    texts: dict[bytes, int | None] = field(default_factory=dict)


class Judged:
    def __init__(self, conn: sqlite3.Connection, names: Iterable[str]) -> None:
        self.conn, self.names = conn, tuple(names)
        self._of: dict[str, _Of] = {}

    def gives_away(self, person: str, text: str) -> bool:
        its, rows = self._of.setdefault(person, _Of()), None
        # what this connection wrote and what another did; within a transaction it may still be taken back
        state = (self.conn.total_changes, int(self.conn.execute("PRAGMA data_version").fetchone()[0]))
        if self.conn.in_transaction or its.state != state:
            rows = self._rows(person)
            self._changed(its, rows.keys())
            its.state = None if self.conn.in_transaction else state
        one = _digest(text)
        upto = its.texts.get(one, 0)
        if upto is not None and upto < its.change:
            rows = self._rows(person) if rows is None else rows
            if len(its.texts) >= MOST:
                its.texts.clear()
            new = [said for key, said in rows.items() if its.keeps[key] > upto]
            its.texts[one] = None if any(gives_away(text, "", said, self.names) for said in new) else its.change
        return its.texts.get(one, 0) is None

    @staticmethod
    def _changed(its: _Of, now: Iterable[bytes]) -> None:
        there = set(now)
        if gone := its.keeps.keys() - there:
            its.keeps = {key: change for key, change in its.keeps.items() if key not in gone}
            its.texts = {text: upto for text, upto in its.texts.items() if upto is not None}
        if new := there - its.keeps.keys():
            its.change += 1
            its.keeps |= dict.fromkeys(new, its.change)

    def _rows(self, person: str) -> dict[bytes, Said]:
        rows = self.conn.execute(
            "SELECT statement, quote, field_kind, field_value, repeat FROM fact WHERE space_id = ? "
            "AND superseded_by IS NULL AND status != 'hidden' AND by_core = 0",
            (f"personal:{person}",),
        )
        return {_digest(tuple(row)): Said(*row) for row in rows}


def _digest(what: object) -> bytes:
    return hashlib.sha256(repr(what).encode()).digest()
