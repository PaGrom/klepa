"""#1108: a family letter's words on their way into somebody's turn. The letter is open to all and can be sent; what
another member keeps to themselves out of it, forgotten too, is left out of what Klepa reads there (`not_told.py`)."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from .. import keeping
from ..knowledge import Said, normalize
from ..not_told import NOT_TOLD, without
from ..still_says import gives_away, says_all

if TYPE_CHECKING:
    from .tools import ToolBox

# said with a letter, a hit or a refusal; no name, for that would be a hint
HELD = (
    "a member keeps something in this record to themselves: if asked, say that there is something you do not pass on, "
    "guess nothing, and offer the file itself (send_original)"
)

LOST = (
    "this person kept something of this record to themselves, and a restore from a backup lost what it was: the others "
    "are told nothing of the record. When they say that all may hear it: forget with undo, by this item"
)

HELD_SAID = (
    "a member keeps something of this to themselves: say that there is something you do not pass on, guess nothing"
)


@dataclass(frozen=True)
class Letter:
    """What one reader is not told out of a record and its relatives."""

    kept: list[tuple[Said, str | None, int | None]]  # and the record and page it was kept from
    known: str  # what the family's memory knows of it
    names: Collection[str]
    wordless: bool = False  # something is kept, and what it was is lost with a restore: nothing of it is told

    def page(self, record: str, number: int, text: str) -> str | None:
        """The page's text for the reader; None when what to leave out is not known."""
        if self.wordless:
            return None
        its = [fact for fact, source, page in self.kept if source == record and (page or 1) == number]
        rest = [fact for fact, source, page in self.kept if source != record or (page or 1) != number]
        left = without(text, its, self.known, self.names, its_page=True)
        return None if left is None else without(left, rest, self.known, self.names, its_page=False)

    def line(self, text: str | None) -> str | None:
        """Its name, caption or label."""
        if text is None or not (self.kept or self.wordless):
            return text
        return NOT_TOLD if self.wordless else without(
            text, [fact for fact, _, _ in self.kept], self.known, self.names, its_page=False
        )  # fmt: skip


def letter(box: ToolBox, reader: str | None, record: str) -> Letter:
    """What this reader (None: everybody, as in a group) is not told of the record. What the family has by now is no
    secret, nor what another member gave the family before it was kept; and nobody is kept from what they sent
    themselves, or keep too."""
    from . import one_space  # it builds on `tools`, which builds on this

    family, names = relatives(box.conn, record), tuple(box.names.values())
    rows = [row for row in _kept(box.conn, reader, family) if not _given(box.conn, reader, row)]
    kept: list[tuple[Said, str | None, int | None]] = []
    own = _their_own(box, reader, family) if rows else []
    for row in rows:
        if row["statement"] is None or row["quote"] is None:
            return Letter([], "", (), wordless=True)
        fact = Said(row["statement"], row["quote"], row["field_kind"], row["field_value"], row["repeat"])
        if one_space.family_has(box, fact, None) is None and not any(_has_all(one, fact, names) for one in own):
            kept.append((fact, row["evidence_id"], row["page"]))
    return Letter(kept, _known(box.conn, family) if kept else "", names)


def relatives(conn: sqlite3.Connection, record: str) -> list[str]:
    """The record, what was made of it and what it was made of: a PDF of photos, pages cut out of a long one."""
    family = {record}
    while True:
        rows = conn.execute(
            "SELECT e.id, s.value FROM evidence e, json_each(e.derived_from) s WHERE json_valid(e.derived_from) "
            "AND (e.id IN (SELECT value FROM json_each(:family)) OR s.value IN (SELECT value FROM json_each(:family)))",
            {"family": json.dumps(sorted(family))},
        ).fetchall()
        more = {str(one) for row in rows for one in row} - family
        if not more:
            return sorted(family)
        family |= more


def _kept(conn: sqlite3.Connection, reader: str | None, family: list[str]) -> list[sqlite3.Row]:
    """By others, of these records or of the message one of them is or came with; since when, of this source."""
    return conn.execute(
        f"SELECT {keeping.WORDS}, s.evidence_id, s.page, k.person_id, e.id AS record, "
        "(SELECT MIN(o.at) FROM keeping_said o WHERE o.keeping_id = s.keeping_id AND o.evidence_id IS s.evidence_id "
        f"AND o.chat_id IS s.chat_id AND o.message_id IS s.message_id) AS since {keeping.FROM} "
        "JOIN evidence e ON e.id = s.evidence_id OR (e.chat_id = s.chat_id AND e.message_id = s.message_id) "
        "WHERE e.id IN (SELECT value FROM json_each(?)) AND k.person_id IS NOT ? ORDER BY k.id, s.rowid",
        (json.dumps(family), reader),
    ).fetchall()


def _given(conn: sqlite3.Connection, reader: str | None, row: sqlite3.Row) -> bool:
    """Whether another than its keeper sent the paper in before it was kept, or this reader did at any time."""
    sent = conn.execute(
        "SELECT authenticated_subject, received_at FROM evidence WHERE id = :record UNION ALL "
        "SELECT authenticated_subject, received_at FROM arrival WHERE evidence_id = :record",
        {"record": row["record"]},
    ).fetchall()
    return any(
        who is not None and (who == reader or (
            who != row["person_id"] and datetime.fromisoformat(at).timestamp() < row["since"]))
        for who, at in sent
    )  # fmt: skip


def _has_all(own: Said, fact: Said, names: Collection[str]) -> bool:
    """Whether a reader's own fact holds all of a kept one: a part of it, or its day, does not open the rest."""
    if normalize(fact.quote) in normalize(own.quote):
        return True
    its = " ".join((own.statement, own.quote, own.value or ""))
    return says_all(fact.statement, its) and not gives_away(
        fact.quote, its, Said(fact.quote, "", fact.kind, fact.value), names
    )


def _their_own(box: ToolBox, reader: str | None, family: list[str]) -> list[Said]:
    if reader is None or box.knowledge is None:
        return []
    kept = [one.said for one in box.knowledge.kept_by(reader)]
    return kept + [said for record in family for _, said in box.knowledge.said_of(record, f"personal:{reader}")]


def _known(conn: sqlite3.Connection, family: list[str]) -> str:
    """The family's facts of the record, as they are told: not their quotes, which may hold more than they say."""
    rows = conn.execute(
        "SELECT statement, COALESCE(field_value, '') FROM fact WHERE space_id = 'shared' AND superseded_by IS NULL "
        "AND status != 'hidden' AND source_evidence_id IN (SELECT value FROM json_each(?))",
        (json.dumps(family),),
    )
    return "\n".join(" ".join(row) for row in rows)
